-- consommer_commande.lua : retire du stock d'un restaurant TOUS les ingrédients
-- d'une commande, en tout ou rien, en piochant d'abord dans les lots qui périment
-- le plus tôt, et publie le résultat sur le bus.
--
-- Pourquoi un script Lua ? Redis exécute un script d'un bloc : aucune autre commande
-- ne peut s'intercaler entre la vérification et le retrait. Deux commandes qui
-- visent le dernier poulet ne peuvent donc pas le prendre toutes les deux.
--
-- Pattern outbox : le retrait ET l'événement qui l'annonce (StockConsomme ou
-- StockInsuffisant) sont écrits dans le même script, donc de façon atomique.
-- Impossible d'avoir un stock modifié sans événement, ou l'inverse.
--
-- Usage (normalement appelé par services/stock.py) :
--   redis-cli --eval /scripts/consommer_commande.lua , <commande> <resto> <aujourdhui> <contexte> <ingr1> <g1> ...
--   commande   : C000001
--   resto      : R01
--   aujourdhui : timestamp Unix de minuit UTC, ou "" pour l'heure du serveur Redis
--   contexte   : JSON {"horodatage": ..., "plats": {"P001": 2}}, recopié dans StockConsomme
--                (Anti-gaspi s'en sert pour compter les ventes réellement servies)
--   ingr / g   : besoin total de la commande par ingrédient, en grammes (déjà agrégé)
--
-- Retour :
--   {"ok"}                    ingrédients retirés, StockConsomme publié
--   {"deja_traitee"}          commande déjà vue : rien n'est retiré ni republié
--   {"refusee", manquants}    stock insuffisant, rien n'est retiré, StockInsuffisant publié.
--                             manquants = JSON {ingrédient: grammes qui manquent}
--
-- Idempotence : un événement CommandePassee peut être livré deux fois (plantage
-- avant XACK). On note chaque commande traitée, refusée comprise : un rejeu ne
-- retire rien et ne republie rien. Comme l'événement part dans la même exécution
-- que le marquage, il ne peut pas avoir été perdu entre les deux.
--
-- Limite connue : le script construit lui-même ses noms de clés (dont bus:evenements).
-- Correct sur un Redis seul, interdit en Redis Cluster.

local STREAM = 'bus:evenements'

local commande = ARGV[1]
local resto    = ARGV[2]
if not commande or not resto or #ARGV < 6 or (#ARGV - 4) % 2 ~= 0 then
  return redis.error_reply("usage : <commande> <resto> <aujourdhui> <contexte> <ingredient> <grammes> ...")
end

local aujourdhui = tonumber(ARGV[3])
if not aujourdhui then
  local t = tonumber(redis.call('TIME')[1])
  aujourdhui = t - (t % 86400)
end
local contexte = cjson.decode(ARGV[4])

local cle_total      = 'stock:' .. resto
local cle_peremption = 'stock:' .. resto .. ':peremption'
local cle_traitees   = 'stock:' .. resto .. ':commandes_traitees'

-- 0. Déjà vue ? Rien à faire : son événement est déjà parti.
if redis.call('SISMEMBER', cle_traitees, commande) == 1 then
  return {'deja_traitee'}
end

-- 1. Lire les besoins
local besoins = {}
for i = 5, #ARGV, 2 do
  local q = tonumber(ARGV[i + 1])
  if not q or q <= 0 then
    return redis.error_reply('quantité invalide pour ' .. ARGV[i])
  end
  table.insert(besoins, {ingredient = ARGV[i], quantite = q})
end

-- 2. TOUT vérifier avant de toucher à quoi que ce soit. Si on retirait au fil
--    de l'eau, un manque sur le 3e ingrédient laisserait les deux premiers
--    déjà retirés : le stock serait faux.
--    Seuls les lots non périmés comptent (score >= aujourd'hui).
local manquants, nb_manquants = {}, 0
for _, b in ipairs(besoins) do
  local cle_lots = 'stock:' .. resto .. ':' .. b.ingredient .. ':lots'
  local disponible = 0
  for _, lot in ipairs(redis.call('ZRANGE', cle_lots, aujourdhui, '+inf', 'BYSCORE')) do
    disponible = disponible + tonumber(redis.call('HGET', 'stock:' .. resto .. ':lot:' .. lot, 'quantite') or 0)
  end
  if disponible < b.quantite then
    manquants[b.ingredient] = b.quantite - disponible
    nb_manquants = nb_manquants + 1
  end
end

if nb_manquants > 0 then
  redis.call('SADD', cle_traitees, commande)
  redis.call('XADD', STREAM, '*', 'type', 'StockInsuffisant', 'donnees',
    cjson.encode({commande = commande, restaurant = resto, manquants = manquants}))
  return {'refusee', cjson.encode(manquants)}
end

-- 3. Retirer, ingrédient par ingrédient, le lot le plus ancien d'abord.
--    On note pour chaque lot touché ce qui a été pris et ce qui reste.
local touches = {}
for _, b in ipairs(besoins) do
  local cle_lots = 'stock:' .. resto .. ':' .. b.ingredient .. ':lots'
  local reste = b.quantite
  for _, lot in ipairs(redis.call('ZRANGE', cle_lots, aujourdhui, '+inf', 'BYSCORE')) do
    if reste == 0 then break end
    local cle_lot = 'stock:' .. resto .. ':lot:' .. lot
    local q = tonumber(redis.call('HGET', cle_lot, 'quantite') or 0)
    local pris = math.min(q, reste)
    reste = reste - pris
    if pris == q then
      -- lot vidé : il disparaît partout
      redis.call('DEL', cle_lot)
      redis.call('ZREM', cle_lots, lot)
      redis.call('ZREM', cle_peremption, lot)
    else
      redis.call('HINCRBY', cle_lot, 'quantite', -pris)
    end
    -- "reste" est la quantité ABSOLUE restante, pas un delta : un abonné qui
    -- rejoue l'événement écrit la même valeur, il est idempotent sans effort.
    table.insert(touches, {lot = lot, ingredient = b.ingredient, pris = pris, reste = q - pris})
  end
  -- Le total dénormalisé suit les lots : invariant total = somme des lots
  redis.call('HINCRBY', cle_total, b.ingredient, -b.quantite)
end

redis.call('SADD', cle_traitees, commande)
redis.call('XADD', STREAM, '*', 'type', 'StockConsomme', 'donnees', cjson.encode({
  commande = commande, restaurant = resto, horodatage = contexte.horodatage,
  plats = contexte.plats, lots = touches}))
return {'ok'}

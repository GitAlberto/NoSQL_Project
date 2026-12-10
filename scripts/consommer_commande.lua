-- consommer_commande.lua : retire du stock d'un restaurant TOUS les ingrédients
-- d'une commande, en tout ou rien, en piochant d'abord dans les lots qui périment
-- le plus tôt.
--
-- Pourquoi un script Lua ? Redis exécute un script d'un bloc : aucune autre commande
-- ne peut s'intercaler entre la vérification et le retrait. Deux commandes qui
-- visent le dernier poulet ne peuvent donc pas le prendre toutes les deux.
--
-- Usage (normalement appelé par services/stock.py) :
--   redis-cli --eval /scripts/consommer_commande.lua , <commande> <resto> <aujourdhui> <ingr1> <g1> <ingr2> <g2> ...
--   commande   : C000001
--   resto      : R01
--   aujourdhui : timestamp Unix de minuit UTC, ou "" pour l'heure du serveur Redis
--   ingr / g   : besoin total de la commande par ingrédient, en grammes (déjà agrégé)
--
-- Retour :
--   {"ok"}                    les ingrédients ont été retirés
--   {"deja_traitee"}          commande déjà retirée : rien n'est retiré une 2e fois
--   {"refusee", manquants}    stock insuffisant, rien n'est retiré.
--                             manquants = JSON {ingrédient: grammes qui manquent}
--
-- Idempotence : un événement CommandePassee peut être livré deux fois (plantage
-- avant XACK). On note donc chaque commande traitée, refusée comprise. Pour une
-- refusée, on garde aussi les manquants : un rejeu renvoie le même refus, ce qui
-- permet à stock.py de republier StockInsuffisant si le premier envoi a été perdu.

local commande = ARGV[1]
local resto    = ARGV[2]
if not commande or not resto or #ARGV < 5 or (#ARGV - 3) % 2 ~= 0 then
  return redis.error_reply("usage : <commande> <resto> <aujourdhui> <ingredient> <grammes> ...")
end

local aujourdhui = tonumber(ARGV[3])
if not aujourdhui then
  local t = tonumber(redis.call('TIME')[1])
  aujourdhui = t - (t % 86400)
end

local cle_total      = 'stock:' .. resto
local cle_peremption = 'stock:' .. resto .. ':peremption'
local cle_traitees   = 'stock:' .. resto .. ':commandes_traitees'
local cle_refusees   = 'stock:' .. resto .. ':commandes_refusees'

-- 0. Déjà vue ? On rejoue le même verdict, sans rien toucher.
if redis.call('SISMEMBER', cle_traitees, commande) == 1 then
  local manquants = redis.call('HGET', cle_refusees, commande)
  if manquants then
    return {'refusee', manquants}
  end
  return {'deja_traitee'}
end

-- 1. Lire les besoins
local besoins = {}
for i = 4, #ARGV, 2 do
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
  local json = cjson.encode(manquants)
  redis.call('SADD', cle_traitees, commande)
  redis.call('HSET', cle_refusees, commande, json)
  return {'refusee', json}
end

-- 3. Retirer, ingrédient par ingrédient, le lot le plus ancien d'abord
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
      -- lot vidé : il disparaît partout, sinon Anti-gaspi le verrait encore
      redis.call('DEL', cle_lot)
      redis.call('ZREM', cle_lots, lot)
      redis.call('ZREM', cle_peremption, lot)
    else
      redis.call('HINCRBY', cle_lot, 'quantite', -pris)
    end
  end
  -- Le total dénormalisé suit les lots : invariant total = somme des lots
  redis.call('HINCRBY', cle_total, b.ingredient, -b.quantite)
end

redis.call('SADD', cle_traitees, commande)
return {'ok'}

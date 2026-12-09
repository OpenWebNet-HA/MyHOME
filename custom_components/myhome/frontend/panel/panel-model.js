/** Pure inventory helpers shared by the panel and its regression tests. */
export function scopedInventory(data, entryId) {
  return {
    gateways: data.gateways.filter((item) => !entryId || item.entry_id === entryId),
    devices: data.devices.filter((item) => !entryId || item.entry_ids.includes(entryId)),
    entities: data.entities.filter((item) => !entryId || item.entry_id === entryId),
  };
}

export function entityName(entity, hass) {
  return entity.name || hass?.states?.[entity.entity_id]?.attributes?.friendly_name
    || entity.original_name || entity.entity_id;
}

export function effectiveArea(entity, devices) {
  return entity.area_id || devices.find((device) => device.id === entity.device_id)?.area_id || "";
}

export const WHO_GATEWAY = "__gateway__";
export const WHO_UNKNOWN = "__unknown__";

export function isGatewayItem(item, gateways = []) {
  if (!item) return false;
  const scopedEntryIds = gateways.map((gateway) => gateway.entry_id).filter(Boolean);
  if (!item.entity_id && Array.isArray(item.gateway_entry_ids)) {
    if (!item.gateway_entry_ids.length) return false;
    if (scopedEntryIds.length) {
      return item.gateway_entry_ids.some((entryId) => scopedEntryIds.includes(entryId));
    }
    return true;
  }
  if (typeof item.is_gateway === "boolean") {
    if (!item.is_gateway) return false;
    if (!item.entity_id && gateways.length && gateways.every((gateway) => gateway.device_id)) {
      return gateways.some((gateway) => gateway.device_id === item.id);
    }
    if (item.entity_id && scopedEntryIds.length && item.entry_id) {
      return scopedEntryIds.includes(item.entry_id);
    }
    return true;
  }
  if (item.who != null) return false;
  const deviceId = item.entity_id ? item.device_id : item.id;
  if (!deviceId) return false;
  const entryIds = item.entity_id ? [item.entry_id] : item.entry_ids || [];
  return gateways.some((gateway) => gateway.device_id && gateway.device_id === deviceId
    && (!entryIds.length || entryIds.includes(gateway.entry_id)));
}

export const whoKey = (item, gateways = []) => {
  if (item?.who != null) return String(item.who);
  return isGatewayItem(item, gateways) ? WHO_GATEWAY : WHO_UNKNOWN;
};

export function compareWho(a, b) {
  if (a === b) return 0;
  const rank = (key) => key === WHO_GATEWAY ? 1 : key === WHO_UNKNOWN ? 2 : 0;
  const diff = rank(a) - rank(b);
  return diff || Number(a) - Number(b);
}

export function groupByWho(items, gateways = []) {
  const groups = new Map();
  for (const item of items) {
    const who = whoKey(item, gateways);
    if (!groups.has(who)) groups.set(who, []);
    groups.get(who).push(item);
  }
  return [...groups].sort(([a], [b]) => compareWho(a, b));
}

function hasAnyState(states) {
  if (!states || typeof states !== "object") return false;
  for (const key in states) {
    if (Object.hasOwn(states, key)) return true;
  }
  return false;
}

export function entityAvailability(entity, hass) {
  if (!entity || entity.disabled_by) return { restored: false, unavailable: false };
  const states = hass?.states;
  const state = states?.[entity.entity_id];
  if (state) {
    return {
      restored: Boolean(state.attributes?.restored),
      unavailable: state.state === "unavailable",
    };
  }
  return {
    restored: Boolean(entity.restored),
    unavailable: entity.available === false || hasAnyState(states),
  };
}

export function groupEntitiesByDevice(entities, devices) {
  const byId = new Map(devices.map((device) => [device.id, device]));
  const groups = new Map();
  for (const entity of entities) {
    const device = byId.get(entity.device_id) || null;
    // A device shared by two config entries still belongs to separate buses.
    const key = JSON.stringify([entity.entry_id, device?.id || null]);
    if (!groups.has(key)) groups.set(key, { device, entryId: entity.entry_id, entities: [] });
    groups.get(key).entities.push(entity);
  }
  return [...groups.values()];
}

export function filterItems(data, scope, view, { query, category, area, who }, hass) {
  const terms = query.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
  const areaName = (id) => data.areas.find((item) => item.id === id)?.name || "";
  return scope[view].filter((item) => {
    const isEntity = view === "entities";
    const device = isEntity ? data.devices.find((device) => device.id === item.device_id) : null;
    const linked = isEntity ? [item] : scope.entities.filter((entity) => entity.device_id === item.id);
    const areaId = isEntity ? effectiveArea(item, data.devices) : item.area_id || "";
    if (who && whoKey(item, scope.gateways) !== who) return false;
    if (area && (area === "__none__" ? !!areaId : areaId !== area)) return false;
    if (category && !linked.some((entity) => entity.domain === category)) return false;
    const text = [
      item.name_by_user, item.name, item.model, item.manufacturer, areaName(areaId),
      device?.name_by_user, device?.name, device?.model, device?.manufacturer,
      item.who == null ? "" : `WHO ${item.who}`,
      item.address?.raw,
      item.address?.a == null ? "" : `A:${item.address.a} A: ${item.address.a}`,
      item.address?.pl == null ? "" : `PL:${item.address.pl} PL: ${item.address.pl}`,
      ...(item.identifiers || []), ...linked.flatMap((entity) => [
        entityName(entity, hass), entity.entity_id, entity.unique_id,
      ]),
    ].filter(Boolean).join(" ").toLocaleLowerCase();
    return terms.every((term) => text.includes(term));
  });
}

export function registryChanges(kind, original, name, areaId) {
  const nameKey = kind === "device" ? "name_by_user" : "name";
  const result = {};
  const normalizedName = name.trim() || null;
  if (normalizedName !== (original[nameKey] || null)) result[nameKey] = normalizedName;
  if ((areaId || null) !== (original.area_id || null)) result.area_id = areaId || null;
  return result;
}

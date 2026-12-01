/* Geometry shared by the map and its regression checks. No inferred connections. */
(function(root){
 'use strict';
 function layoutNetwork(devices,edges,width){
  const cardWidth=210,cardHeight=96,gap=20,padding=24;
  width=Math.max(270,Math.floor(width));
  const columns=Math.max(1,Math.min(8,Math.floor((width-padding*2+gap)/(cardWidth+gap))));
  const spacing=columns>1?Math.max(gap,(width-padding*2-columns*cardWidth)/(columns-1)):0;
  const positions=Object.create(null),groups=[],occupied=devices.filter(d=>Number.isFinite(d.x)&&Number.isFinite(d.y)).map(d=>({x:d.x,y:d.y}));
  const linked=new Set(edges.flatMap(e=>[e.source,e.target]));
  const rank=d=>d.kind==='Coordinator'?0:d.kind==='router'||d.kind==='bridge'||d.kind==='Router'?1:linked.has(d.id)?2:3;
  let y=24,maxX=width,maxY=200;
  for(const network of ['lan','zigbee']){
   const members=devices.filter(d=>d.network===network).sort((a,b)=>rank(a)-rank(b)||String(a.ip||a.ieee||a.id).localeCompare(String(b.ip||b.ieee||b.id),'en',{numeric:true}));
   if(!members.length)continue;
   groups.push({network,y,count:members.length});let slot=0,bottom=y+50;
   for(const d of members){
    let p;
    if(Number.isFinite(d.x)&&Number.isFinite(d.y))p={x:d.x,y:d.y};
    else{
     do{p={x:columns===1?Math.max(padding,(width-cardWidth)/2):padding+(slot%columns)*(cardWidth+spacing),y:y+58+Math.floor(slot/columns)*(cardHeight+gap)};slot++;}
     while(occupied.some(o=>Math.abs(o.x-p.x)<cardWidth+12&&Math.abs(o.y-p.y)<cardHeight+12));
     occupied.push(p);
    }
    positions[d.id]=p;bottom=Math.max(bottom,p.y+cardHeight);maxX=Math.max(maxX,p.x+cardWidth+padding);
   }
   y=bottom+48;maxY=y;
  }
  return {positions,groups,width:maxX,height:Math.max(200,maxY),columns,cardWidth,cardHeight};
 }
 const dimensions = {
  gateway: {width: 200, height: 80},
  infrastructure: {width: 184, height: 76},
  endpoint: {width: 152, height: 54}
 };
 const domains = ['lan', 'wlan', 'zigbee', 'unknown'];
 const compareIds = new Intl.Collator('en', {numeric:true}).compare;

 // Keep a single physical/logical neighbor pair, even if multiple sources or both
 // mesh directions describe it. The orientation of every signal sample is retained.
 function collectLinks(byId, edges) {
  const pairs = new Map();
  for (const edge of edges) {
   const {source, target} = edge;
   if (source === target || !byId.has(source) || !byId.has(target)) continue;
   const key = JSON.stringify([source, target].sort());
   if (!pairs.has(key)) pairs.set(key, {key, reports: []});
   pairs.get(key).reports.push(edge);
  }
  const priority = {manual: 0, local: 1, fritz: 2, zigbee: 3};
  return [...pairs.values()].map(({key, reports}) => {
   reports.sort((a, b) => (priority[a.origin] ?? 3) - (priority[b.origin] ?? 3)
    || String(a.source).localeCompare(String(b.source)) || String(a.target).localeCompare(String(b.target)));
   const primary = reports[0], origins = [...new Set(reports.map(e => e.origin))];
   const type = reports.map(e => e.origin === 'zigbee' ? 'zigbee' : e.type)
    .find(value => ['lan', 'wlan', 'zigbee'].includes(value)) || 'unknown';
   const directions = [];
   for (const {source, target, lqi} of reports) {
    if (Number.isFinite(lqi) && !directions.some(v => v.source === source && v.target === target && v.lqi === lqi))
     directions.push({source, target, lqi});
   }
   return {key, source:primary.source, target:primary.target, origin:primary.origin, type, origins, directions};
  }).sort((a,b) => a.key < b.key ? -1 : a.key > b.key ? 1 : 0);
 }

 function infrastructureKind(device) {
  const kind = String(device.kind || '').toLowerCase();
  if (device.network === 'zigbee') {
   return ['coordinator', 'router'].includes(kind) ? kind : 'endpoint';
  }
  if (['repeater', 'switch', 'bridge'].includes(kind)) return kind;
  if (['ap', 'accesspoint', 'access_point', 'access point'].includes(kind)) return 'accesspoint';
  const model = String(device.model || '');
  const identity = model + ' ' + (device.name || '');
  if (/FRITZ!\s*Repeater|\bmesh repeater\b/i.test(identity)) return 'repeater';
  if (/\baccess[ -]?point\b/i.test(identity)) return 'accesspoint';
  if (/\b(ethernet|network|managed|unmanaged|gigabit|poe)[ -]+switch\b|\bTL-SG\d/i.test(identity)) return 'switch';
  if (/^switch$/i.test(model)) return 'switch';
  if (kind === 'router' || /FRITZ!Box/i.test(identity)) return 'router';
  return 'endpoint';
 }

 function classifyTopology(devices, edges) {
  const byId = new Map(devices.map(device => [device.id, device]));
  // A FRITZ!Box model also occurs as a secondary router. Only the confirmed
  // gateway can anchor a gateway path.
  const gateway = devices.find(device => device.gateway);
  const deviceGroups = Object.create(null), deviceRoles = Object.create(null), deviceKinds = Object.create(null);
  const deviceMedia = Object.create(null);
  const neighbors = new Map(devices.map(device => [device.id, new Set()]));
  const connectionTypes = new Map();
  const links = collectLinks(byId, edges);
  for (const edge of links) {
   neighbors.get(edge.source).add(edge.target);
   neighbors.get(edge.target).add(edge.source);
   if (edge.type === 'lan' || edge.type === 'wlan') connectionTypes.set(edge.target, edge.type);
  }
  for (const device of devices) {
   const kind = device.id === gateway?.id ? 'gateway' : infrastructureKind(device);
   deviceKinds[device.id] = kind;
   deviceRoles[device.id] = kind === 'gateway' || kind === 'endpoint' ? kind : 'infrastructure';
   const medium = [device.parent && device.connection_type, device.detected_connection_type,
    device.connection_type, connectionTypes.get(device.id)]
    .find(type => type === 'lan' || type === 'wlan');
   deviceMedia[device.id] = device.network === 'zigbee' ? 'zigbee' : medium || 'unknown';
   deviceGroups[device.id] = kind === 'gateway' ? 'gateway' : deviceMedia[device.id];
  }

  // Give genuine neighbors a common branch order, even when a later filter hides their parent.
  const depth = new Map(), order = new Map(), parents = new Map();
  const sectionOf = Object.create(null);
  for (const d of devices) {
   const linked = neighbors.get(d.id).size > 0;
   if (d.network === 'zigbee') sectionOf[d.id] = 'zigbee';
   else sectionOf[d.id] = linked || d.id === gateway?.id ? 'network' : 'unknown';
  }
  const anchors = devices.filter(d => ['gateway','coordinator'].includes(deviceKinds[d.id]))
   .map(d => d.id).sort();
  const kindOrder = {gateway:0, coordinator:0, switch:1, router:2, bridge:3, accesspoint:4, repeater:5, endpoint:6};
  const byRole = (a,b) => kindOrder[deviceKinds[a]] - kindOrder[deviceKinds[b]] || (a < b ? -1 : a > b ? 1 : 0);
  const visit = (roots, stayInNetwork = false) => {
   const queue = [];
   for (const id of roots) {
    if (!depth.has(id)) { depth.set(id, 0); parents.set(id, null); queue.push(id); }
   }
   for (let i = 0; i < queue.length; i++) {
    const id = queue[i];
    order.set(id, order.size);
    for (const other of [...neighbors.get(id)].sort(byRole)) {
     if (depth.has(other)) continue;
     if (stayInNetwork && (byId.get(other).network === 'zigbee') !== (byId.get(id).network === 'zigbee')) continue;
     depth.set(other, depth.get(id) + 1);
     parents.set(other, id);
     queue.push(other);
    }
   }
  };
  visit(anchors, true);
  for (const device of devices) {
   if (deviceRoles[device.id] === 'infrastructure' && !depth.has(device.id)) visit([device.id]);
  }
  // Isolated devices have no topology depth. Keep them together after traced branches.
  for (const device of devices) {
   if (!depth.has(device.id) && neighbors.get(device.id).size) visit([device.id]);
  }
  const anchorSet = new Set(anchors);
  function pathTo(id) {
   if (!parents.has(id)) return [];
   const path = [];
   for (let cursor = id; cursor != null; cursor = parents.get(cursor)) path.push(cursor);
   return anchorSet.has(path[path.length - 1]) ? path.reverse() : [];
  }
  function matchesNetwork(device, filter) {
   if (filter === 'all') return true;
   if (filter === 'home') return device.network === 'lan';
   if (filter === 'lan' || filter === 'wlan') return deviceMedia[device.id] === filter;
   return deviceGroups[device.id] === filter;
  }
  return {gateway: gateway?.id, deviceGroups, deviceMedia, deviceRoles, deviceKinds, neighbors, depth, order,
   links, linkByKey:new Map(links.map(link => [link.key, link])), parents, sectionOf, pathTo, matchesNetwork};
 }

 function withinLane(a, b) {
  return a.x < b.x + b.width + 12 && b.x < a.x + a.width + 12 &&
   a.y < b.y + b.height + 12 && b.y < a.y + a.height + 12;
 }

 function placeMembers(group, members, stage, topology, filtering) {
  const gutter = 16, gap = 16;
  const cellWidth = Math.max(...members.map(d => stage.sizes[d.id].width));
  const columns = Math.max(1, Math.floor((group.width - gutter * 2 + gap) / (cellWidth + gap)));
  const cellX = column => group.x + (group.width - columns * cellWidth - (columns - 1) * gap) / 2 + column * (cellWidth + gap);
  let y = group.contentTop, rowHeight = 0, column = 0, lastDepth;
  const slots = new Map();
  for (const device of members) {
   const depth = topology.depth.get(device.id), size = stage.sizes[device.id];
   if (rowHeight && (column === columns || lastDepth !== depth)) {
    y += rowHeight + gap;
    rowHeight = 0;
    column = 0;
   }
   slots.set(device.id, {x: cellX(column++) + (cellWidth - size.width) / 2, y, ...size});
   rowHeight = Math.max(rowHeight, size.height);
   lastDepth = depth;
  }
  let bottom = y + rowHeight;
  const pinned = new Map();
  if (!filtering) {
   for (const d of members) {
    const rect = {x: d.x, y: d.y, ...stage.sizes[d.id]};
    if (d.layout_group !== group.network || !Number.isFinite(d.x) || !Number.isFinite(d.y)) continue;
    // Positions from a wider or previously expanded layout may no longer fit.
    if (d.x < group.x + 12 || d.x + rect.width > group.x + group.width - 12 ||
        d.y < group.contentTop || d.y + rect.height > bottom + gap) continue;
    if (![...pinned.values()].some(other => withinLane(rect, other))) pinned.set(d.id, rect);
   }
  }
  const reservations = [...pinned.values()];
  for (const rect of reservations) bottom = Math.max(bottom, rect.y + rect.height);
  let overflowY = bottom + gap, overflowColumn = 0, overflowHeight = 0;
  for (const d of members) {
   let rect = pinned.get(d.id);
   if (!rect) {
    rect = slots.get(d.id);
    if (reservations.some(other => withinLane(rect, other))) {
     if (overflowColumn === columns) {
      overflowY += overflowHeight + gap;
      overflowColumn = 0;
      overflowHeight = 0;
     }
     rect = {...rect, x: cellX(overflowColumn++) + (cellWidth - rect.width) / 2, y: overflowY};
     overflowHeight = Math.max(overflowHeight, rect.height);
    }
   }
   stage.positions[d.id] = {x: rect.x, y: rect.y};
   bottom = Math.max(bottom, rect.y + rect.height);
  }
  return bottom;
 }

 function layoutGroups(devices, edges, width, expanded = new Set(), options = {}) {
  width = Math.max(270, Math.floor(width));
  const topology = options.topology || classifyTopology(options.allDevices || devices, edges);
  const {gateway, deviceGroups, deviceRoles, deviceKinds} = topology;
  const filtering = Boolean(options.filtering), mobile = width < 600;
  const stage = {width, height: 200, positions: Object.create(null), sizes: Object.create(null),
   groups: [], gateway, deviceGroups, deviceRoles, deviceKinds, columns: 1,
   cardWidth: dimensions.endpoint.width, cardHeight: dimensions.endpoint.height};
  const membersByGroup = new Map(domains.map(key => [key, []]));
  let top = 16;
  for (const d of devices) {
   stage.sizes[d.id] = dimensions[deviceRoles[d.id]];
   if (d.id === gateway) {
    const size = stage.sizes[d.id];
    stage.positions[d.id] = {x: (width - size.width) / 2, y: 16};
    top = 16 + size.height + 36;
   } else {
    membersByGroup.get(deviceGroups[d.id]).push(d);
   }
  }
  const keys = domains.filter(key => membersByGroup.get(key).length || (!filtering && key !== 'unknown'));
  const primaryKeys = keys.filter(key => key !== 'unknown');
  const firstPopulated = keys.find(key => membersByGroup.get(key).length);
  const columns = width >= 860 ? Math.max(1, primaryKeys.length) : 1;
  stage.columns = columns;
  let bottom = top, nextY = top;
  for (const key of keys) {
   const members = membersByGroup.get(key);
   const inPrimaryRow = columns > 1 && key !== 'unknown';
   const groupWidth = inPrimaryRow ? (width - 32 - (columns - 1) * 16) / columns : width - 32;
   const x = inPrimaryRow ? 16 + primaryKeys.indexOf(key) * (groupWidth + 16) : 16;
   const y = inPrimaryRow ? top : nextY;
   const defaultFold = !filtering && (mobile ? key !== firstPopulated : key === 'unknown');
   const collapsed = options.collapsed ? options.collapsed.has(key) : defaultFold;
   // Empty mobile sections are kept to a header, with setup available in Sources.
   const group = {network: key, x, y, width: groupWidth, contentTop: y + 62, height: 52,
    collapsed: collapsed || (!members.length && mobile), canCollapse: Boolean(members.length),
    count: members.length, ids: [], hidden: members.length};
   stage.groups.push(group);
   if (!group.collapsed && members.length) {
    const rank = d => topology.depth.get(d.id) ?? Infinity;
    const sorted = [...members].sort((a, b) =>
     rank(a) - rank(b) || (topology.order.get(a.id) ?? Infinity) - (topology.order.get(b.id) ?? Infinity));
    const cap = key === 'zigbee' || key === 'unknown' ? 5 : 4;
    let shown = sorted;
    if (!filtering && !expanded.has(key) && sorted.length > cap) {
     const preferred = sorted.filter(d => deviceRoles[d.id] === 'infrastructure');
     const preview = new Set([...preferred, ...sorted].slice(0,cap).map(d => d.id));
     shown = sorted.filter(d => preview.has(d.id));
    }
    group.ids = shown.map(d => d.id);
    group.hidden = members.length - shown.length;
    const end = placeMembers(group, shown, stage, topology, filtering);
    group.height = end - group.y + 16;
    if (!filtering && sorted.length > cap) {
     group.control = {x: x + 16, y: end + 12, width: groupWidth - 32, height: 36};
     group.height += 48;
    }
   } else if (!group.collapsed) {
    group.height = 118;
   }
   bottom = Math.max(bottom, y + group.height);
   nextY = bottom + 16;
  }
  stage.height = Math.max(200, bottom + 16);
  return stage;
 }

 const topologyCardSize = {
  gateway: {width: 224, height: 84},
  infrastructure: {width: 200, height: 76},
  endpoint: {width: 200, height: 72}
 };
 const compactTopologyCardSize = {
  gateway: {width: 184, height: 80},
  infrastructure: {width: 178, height: 74},
  endpoint: {width: 162, height: 66}
 };

 // An observed breadth-first tree controls card placement only. All measured
 // links, including additional mesh links and cycles, stay in topology.links.
 function topologyRows(ids, topology) {
  const visible = new Set(ids), levels = new Map(), children = new Map(), rows = [];
  for (const id of ids) {
   const parent = topology.parents.get(id);
   const level = visible.has(parent) ? levels.get(parent) + 1 : 0;
   levels.set(id, level);
   if (!rows[level]) rows[level] = [];
   rows[level].push(id);
   if (visible.has(parent)) {
    if (!children.has(parent)) children.set(parent, []);
    children.get(parent).push(id);
   }
  }
  return {rows, children};
 }

 function positionSection(ids, section, stage, topology) {
  const {rows, children} = topologyRows(ids, topology);
  const gap = 20, inset = 14;
  const innerWidth = section.width - inset * 2;
  const cardWidth = ids.reduce((largest,id) => Math.max(largest,stage.sizes[id].width),0);
  const columns = Math.max(1, Math.floor((innerWidth + gap) / (cardWidth + gap)));
  stage.columns = Math.max(stage.columns, columns);
  let y = section.contentTop;

  // When the branches fit, give each terminal branch one lane. Its parent is
  // centered over exactly its own children, even for an unbalanced tree.
  const span = new Map();
  for (let i = ids.length - 1; i >= 0; i--) {
   const id = ids[i], family = children.get(id);
   span.set(id, family ? family.reduce((n, child) => n + span.get(child), 0) : 1);
  }
  const laneCount = rows[0].reduce((n, id) => n + span.get(id), 0);
  const treeFits = section.network !== 'unknown' && laneCount <= columns;
  const startLane = new Map();
  function assignLanes(family, start) {
   for (const id of family) {
    startLane.set(id, start);
    start += span.get(id);
   }
  }
  if (treeFits) assignLanes(rows[0], 0);
  for (const row of rows) {
   for (let at = 0; at < row.length; at += columns) {
    const batch = row.slice(at, at + columns);
    const gridWidth = batch.length * cardWidth + (batch.length - 1) * gap;
    const gridLeft = section.network === 'unknown' ? section.x + inset : section.x + (section.width - gridWidth) / 2;
    let rowHeight = 0;
    for (const [index, id] of batch.entries()) {
     const size = stage.sizes[id];
     let center = gridLeft + index * (cardWidth + gap) + cardWidth / 2;
     if (treeFits) {
      // Restrict the separation of a tiny tree on a very wide monitor.
      const treeWidth = Math.min(innerWidth, laneCount * (cardWidth + 100));
      const laneWidth = treeWidth / laneCount;
      center = section.x + (section.width - treeWidth) / 2 + (startLane.get(id) + span.get(id) / 2) * laneWidth;
      if (children.has(id)) assignLanes(children.get(id), startLane.get(id));
     }
     stage.positions[id] = {x: Math.round(center - size.width / 2), y};
     rowHeight = Math.max(rowHeight, size.height);
    }
    y += rowHeight + gap;
   }
   if (section.network !== 'unknown') y += 20;
  }
  return y - gap - (section.network === 'unknown' ? 0 : 20);
 }

 function applySavedPositions(devices, section, stage, bottom) {
  const pins = new Map();
  for (const id of section.ids) {
   const d = devices.get(id);
   if (d.layout_group !== stage.deviceGroups[id] || !Number.isFinite(d.x) || !Number.isFinite(d.y)) continue;
   const rect = {x: d.x, y: d.y, ...stage.sizes[id]};
   if (rect.x < section.x + 12 || rect.x + rect.width > section.x + section.width - 12 ||
       rect.y < section.contentTop || rect.y + rect.height > bottom + 16) continue;
   if (![...pins.values()].some(other => withinLane(rect, other))) pins.set(id, rect);
  }
  if (!pins.size) return bottom;
  const pinned = [...pins.values()];
  const displaced = [];
  for (const id of section.ids) {
   const pin = pins.get(id);
   if (pin) {
    stage.positions[id] = {x:pin.x, y:pin.y};
    bottom = Math.max(bottom, pin.y + pin.height);
   } else if (pinned.some(other => withinLane({...stage.positions[id], ...stage.sizes[id]}, other))) {
    displaced.push(id);
   }
  }
  if (displaced.length) {
   bottom = positionSection(displaced, {...section, contentTop:bottom + 20}, stage,
    {parents: new Map()});
  }
  return bottom;
 }

 function layoutTopology(shownDevices, topology, width, options = {}) {
  width = Math.max(270, Math.floor(width));
  const {gateway, deviceGroups, deviceRoles, deviceKinds, sectionOf} = topology;
  const stage = {width, height: 200, positions: Object.create(null), sizes: Object.create(null),
   groups: [], gateway, deviceGroups, deviceRoles, deviceKinds, sectionOf, columns: 1};
  const devices = new Map(shownDevices.map(d => [d.id, d]));
  const sections = {network: [], unknown: [], zigbee: []};
  const cardSizes = width < 560 ? compactTopologyCardSize : topologyCardSize;
  for (const id of devices.keys()) {
   if (!sectionOf[id]) continue;
   stage.sizes[id] = cardSizes[deviceRoles[id]];
   sections[sectionOf[id]].push(id);
  }
  let y = 12;
  for (const [network, members] of Object.entries(sections)) {
   if (!members.length) continue;
   const sorted = [...members].sort((a,b) =>
    (topology.order.get(a) ?? Infinity) - (topology.order.get(b) ?? Infinity) ||
    compareIds(a,b));
   const collapsed = Boolean(options.collapsed?.has(network));
   const cap = network === 'zigbee' ? 64 : sorted.length;
   const ids = collapsed ? [] : !options.filtering && !options.expanded?.has(network) ? sorted.slice(0,cap) : sorted;
   const section = {network, x: 10, y, width: width - 20, height: 48, contentTop: y + 56,
    canCollapse: true, collapsed, count: sorted.length, ids, hidden: sorted.length - ids.length};
   stage.groups.push(section);
   if (ids.length) {
    let bottom = positionSection(ids, section, stage, topology);
    if (!options.filtering) bottom = applySavedPositions(devices, section, stage, bottom);
    section.ids = [...ids].sort((a, b) => stage.positions[a].y - stage.positions[b].y ||
     stage.positions[a].x - stage.positions[b].x);
    if (!options.filtering && sorted.length > cap) {
     section.control = {x: section.x + 14, y: bottom + 14, width: section.width - 28, height: 36};
     bottom = section.control.y + section.control.height;
    }
    section.height = bottom - y + 16;
   }
   y += section.height + 18;
  }
  stage.height = Math.max(200, y);
  return stage;
 }

 const api = {layoutNetwork, classifyTopology, layoutGroups, layoutTopology};
 if (typeof module !== 'undefined' && module.exports) module.exports = api;
 else root.RunvardMapLayout = api;
})(globalThis);

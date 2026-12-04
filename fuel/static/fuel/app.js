/* Leaflet is bundled locally. The route and state outlines work without tiles. */
const byId = (id) => document.getElementById(id);
const map = L.map('map', {scrollWheelZoom: false}).setView([39.6, -98], 4);
map.attributionControl.addAttribution('Road data © OpenStreetMap contributors · Outlines U.S. Census');
fetch('/static/fuel/us_states.geojson').then(r => r.json()).then(data => L.geoJSON(data, {style: {color: '#8caaa0', fillColor: '#dce7df', fillOpacity: .3, weight: .7}, interactive: false}).addTo(map));
let routeLayer = L.layerGroup().addTo(map);
const money = (value) => new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD'}).format(value);
const decimal = (value) => Number(value).toLocaleString('en-US', {maximumFractionDigits: 2});
function readLocation(text) {
  const pair = text.trim().split(',').map(v => Number(v.trim()));
  return pair.length === 2 && pair.every(Number.isFinite) ? {latitude: pair[0], longitude: pair[1]} : text.trim();
}
byId('fuel').addEventListener('input', () => { byId('fuel-value').textContent = `${byId('fuel').value} gal`; });
byId('mode').addEventListener('change', () => {
  if (byId('mode').value === 'gap') { byId('start').value = 'Los Angeles, CA'; byId('finish').value = 'Seattle, WA'; }
  else if (byId('mode').value !== 'live') { byId('start').value = 'Chicago, IL'; byId('finish').value = 'Denver, CO'; }
});
function cell(text) { const td = document.createElement('td'); td.textContent = text; return td; }
byId('planner').addEventListener('submit', async (event) => {
  event.preventDefault();
  byId('submit').disabled = true;
  byId('status').textContent = 'Calculating the route and fuel ledger…';
  byId('status').className = '';
  const payload = {start: readLocation(byId('start').value), finish: readLocation(byId('finish').value), starting_fuel_gallons: Number(byId('fuel').value)};
  if (byId('mode').value !== 'live') payload.demo = byId('mode').value;
  try {
    const response = await fetch('/api/v1/fuel-plans', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
    const result = await response.json();
    // Omit the large road geometry only from the on-screen text preview.
    byId('response').textContent = JSON.stringify({...result, route: result.route ? '(GeoJSON displayed on map)' : undefined}, null, 2);
    routeLayer.clearLayers();
    if (result.route) {
      const line = L.geoJSON(result.route, {filter: f => f.properties.kind === 'route', style: {color: '#356cba', weight: 4}, interactive: false}).addTo(routeLayer);
      line.bringToFront();
      map.fitBounds(line.getBounds(), {padding: [30, 30]});
      const geometry = result.route.features[0].geometry.coordinates;
      const first = geometry[0][0], last = geometry[geometry.length - 1].at(-1);
      for (const [label, point] of [['Start', first], ['Finish', last]]) {
        L.circleMarker([point[1], point[0]], {radius: 5, color: '#356cba', fillColor: 'white', fillOpacity: 1, weight: 2}).bindTooltip(label, {permanent: true, direction: 'top'}).addTo(routeLayer);
      }
      (result.stops || []).forEach((stop, index) => {
        const label = document.createElement('div');
        label.textContent = `${stop.name} · Buy ${decimal(stop.gallons_bought)} gal · ${money(stop.estimated_spend)}`;
        L.marker([stop.latitude, stop.longitude], {icon: L.divIcon({className: 'fuel-pin', html: String(index + 1), iconSize: [26,26], iconAnchor: [13,13]})}).bindPopup(label).addTo(routeLayer);
      });
    }
    const totals = result.totals;
    byId('distance').textContent = totals ? decimal(totals.road_miles) : '—';
    byId('gallons').textContent = totals ? `${decimal(totals.gallons_purchased)} gal` : '—';
    byId('spend').textContent = totals ? money(totals.estimated_spend) : '—';
    byId('calls').textContent = result.upstream_request_count ?? '—';
    byId('mode-label').textContent = `${result.data_mode === 'fixture' ? 'FIXTURE DEMO' : 'LIVE'} · ${result.verification?.status || result.status} · ${result.latency_ms ?? '—'} ms`;
    byId('stops').replaceChildren();
    for (const stop of result.stops || []) {
      const tr = document.createElement('tr');
      const name = cell(stop.name); const small = document.createElement('span'); small.className = 'station-id'; small.textContent = `OPIS ${stop.opis_id}`; name.append(small);
      tr.append(name, cell(`${decimal(stop.arrival_gallons)} gal`), cell(`${decimal(stop.gallons_bought)} gal`), cell(money(stop.price_per_gallon)), cell(money(stop.estimated_spend)));
      byId('stops').append(tr);
    }
    if (!result.stops?.length) { const tr = document.createElement('tr'); const td = cell(totals ? 'No fuel purchases needed.' : 'No verified purchases returned.'); td.colSpan = 5; tr.append(td); byId('stops').append(tr); }
    byId('legs').replaceChildren();
    for (const leg of result.legs || []) { const line = document.createElement('div'); line.textContent = `${leg.from} → ${leg.to} · ${decimal(leg.road_miles)} mi · arrive with ${decimal(leg.arrival_gallons)} gal`; byId('legs').append(line); }
    byId('status').textContent = response.ok ? `${result.demo?.description || 'Fuel plan calculated.'} ${result.verification.status}.` : `${result.reason || result.error} ${result.detail?.message || ''}`;
    if (!response.ok) byId('status').className = 'error';
  } catch (error) { byId('status').textContent = `Request failed. ${error.message}`; byId('status').className = 'error'; }
  finally { byId('submit').disabled = false; }
});

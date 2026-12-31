"use strict";

const byId = id => document.getElementById(id);
const form = byId("planner");
const statusLine = byId("status");
const stops = byId("stops");
const fit = byId("fit");
const notice = byId("map-notice");
const params = new URLSearchParams(location.search);
const linked = params.has("start") && params.has("finish");
const pins = [];
const fmt = n => n.toLocaleString("en-US", {maximumFractionDigits: 3});
let map, layers, line;

function element(tag, text, className) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

function mapWarning(message) {
  notice.textContent = message;
  notice.hidden = false;
}

if (window.L && byId("leaflet-css").sheet) {
  map = L.map("map", {scrollWheelZoom: false, zoomSnap: 0.25});
  map.on("zoomend", spaceLabels);
  map.on("resize", () => {
    if (!fit.hidden && !pins.some(pin => pin.isPopupOpen())) fitRoute();
  });
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    attribution: '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors (<a href="https://opendatacommons.org/licenses/odbl/">ODbL</a>)',
  }).on("tileerror", () => mapWarning("Some map tiles are unavailable. See the itinerary for stop details."))
    .addTo(map);
  layers = L.layerGroup().addTo(map);
  if (!linked) map.setView([39, -98], 4);
  fit.addEventListener("click", fitRoute);
} else {
  mapWarning("Map unavailable. You can still plan a trip and read the itinerary.");
}

function fitRoute() {
  map.fitBounds(line.getBounds(), {padding: [36, 36], animate: false});
}

// Offset crowded labels, never the waypoint. The stem ends at the real coordinate.
function spaceLabels() {
  const points = pins.map(pin => map.latLngToContainerPoint(pin.getLatLng()));
  const placed = [];
  pins.forEach((pin, i) => {
    const point = points[i];
    const crowded = points.some((other, j) => i !== j && point.distanceTo(other) < 35);
    let shift = 0;
    if (i >= 2 && crowded) {
      const direction = i % 2 ? 1 : -1;
      for (let step = 1; step <= pins.length; step++) {
        shift = 35 * Math.ceil(step / 2) * direction * (step % 2 ? 1 : -1);
        if (placed.every(p => p.distanceTo(point.add([0, shift])) >= 34)) break;
      }
    }
    placed.push(point.add([0, shift]));
    const icon = pin.getElement();
    icon.style.marginTop = `${shift - 15}px`;
    icon.style.setProperty("--stem", `${Math.max(0, Math.abs(shift) - 14)}px`);
    icon.classList.toggle("below", shift > 0);
    pin.getPopup().options.offset = L.point(0, shift - 10);
  });
}

function marker(coordinates, label, text, kind = "") {
  const [lon, lat] = coordinates;
  const icon = L.divIcon({className: `pin ${kind}`, html: element("span", label), iconSize: [30, 30]});
  const pin = L.marker([lat, lon], {icon, title: text, riseOnHover: true})
    .bindPopup(element("div", text), {offset: [0, -10]}).addTo(layers);
  pin.getElement().setAttribute("aria-label", text);
  pins.push(pin);
  return pin;
}

function addStop(stop, number) {
  const location = `${stop.address}, ${stop.city}, ${stop.state}`;
  const purchase = `${fmt(stop.gallons)} gal × $${stop.price_per_gallon} · $${stop.cost_usd}`;
  const heading = `Mile ${fmt(stop.mile)} · ${stop.name}`;
  const item = element("li", "");
  const row = element(map ? "button" : "div", "", "stop");
  const details = element("span", "");
  details.append(element("strong", heading), element("small", location), element("span", purchase, "stop-details"));
  row.append(element("span", number, "badge"), details);
  item.append(row);
  stops.append(item);
  if (!map) return;

  const pin = marker(stop.coordinates, number, `Stop ${number} · ${heading}\n${location}\n${purchase}`);
  pin.on("popupopen", () => row.setAttribute("aria-current", "true"));
  pin.on("popupclose", () => row.removeAttribute("aria-current"));
  row.addEventListener("click", () => {
    byId("map").scrollIntoView({block: "nearest"});
    map.setView(pin.getLatLng(), Math.max(map.getZoom(), 10), {animate: false});
    pin.openPopup();
    pin.getElement().focus({preventScroll: true});
  });
}

function show(data, headers) {
  byId("title").textContent = `${data.start.label} → ${data.finish.label}`;
  byId("distance").textContent = `${fmt(data.distance_miles)} mi · ${fmt(data.gallons_used)} gal used`;
  const initial = data.starting_fuel;
  const station = initial.station;
  byId("initial").textContent = `$${initial.cost_usd}`;
  byId("cash").textContent = `$${data.en_route_cost_usd}`;
  byId("total").textContent = `$${data.total_fuel_cost_usd}`;
  byId("basis").textContent = `Starting fuel used is valued at $${initial.price_per_gallon}/gal from ${station.name}, ${station.city}, ${station.state}, ${fmt(initial.distance_from_start_miles)} mi from the start.`;
  const count = data.stops.length;
  const message = count ? `${count} fuel stop${count === 1 ? "" : "s"}` : "No fuel stops needed";
  byId("stops-heading").textContent = message;
  const calls = headers.get("X-Routing-Calls");
  byId("routing").textContent = `${headers.get("X-Route-Cache") === "HIT" ? "Cached route" : "New route"} · ${calls} routing call${calls === "1" ? "" : "s"}`;
  byId("results").hidden = false;
  if (map) {
    line = L.geoJSON(data.geometry, {style: {color: "#124acc", weight: 5, opacity: 0.94}}).addTo(layers);
    fitRoute();
    fit.hidden = false;
    marker(data.start.coordinates, "A", `Start · ${data.start.label}`, "start");
    marker(data.finish.coordinates, "B", `Finish · ${data.finish.label}`, "finish");
  }
  data.stops.forEach((stop, i) => addStop(stop, i + 1));
  if (map) spaceLabels();
  statusLine.className = "sr-only";
  statusLine.textContent = `Route ready. ${message}. Total fuel cost $${data.total_fuel_cost_usd}.`;
  if (location.href !== data.map_url) history.replaceState(null, "", data.map_url);
}

form.addEventListener("submit", async event => {
  event.preventDefault();
  if (byId("submit").disabled) return;
  const query = new URLSearchParams(new FormData(form));
  byId("submit").disabled = true;
  byId("welcome").hidden = byId("results").hidden = fit.hidden = true;
  stops.replaceChildren();
  pins.length = 0;
  layers?.clearLayers();
  statusLine.className = "";
  statusLine.textContent = "Calculating road miles and checking fuel stops…";
  document.querySelector(".sidebar").scrollTop = 0;
  try {
    const response = await fetch(`/api/route/?${query}`);
    const body = await response.json();
    if (response.ok) {
      show(body, response.headers);
    } else {
      statusLine.className = "error";
      statusLine.textContent = body.error.message;
    }
  } catch {
    statusLine.className = "error";
    statusLine.textContent = "Could not load the route. Check the local server and try again.";
  } finally {
    if (statusLine.className === "error" && location.search) history.replaceState(null, "", "/");
    if (map && !map.getZoom()) map.setView([39, -98], 4);
    byId("submit").disabled = false;
  }
});

function plan(start, finish) {
  form.elements.start.value = start;
  form.elements.finish.value = finish;
  form.requestSubmit();
}

for (const example of document.querySelectorAll(".example")) {
  example.addEventListener("click", () => plan(example.dataset.start, example.dataset.finish));
}
if (linked) plan(params.get("start"), params.get("finish"));

"""A Leaflet map of every image, on which images can be excluded and included.

This is a Streamlit component (``st.components.v2``), so it can send what the
user clicks back to Python. Leaflet is bundled (see static/), because some
networks block the CDNs it is usually loaded from; only the map tiles come
from the internet.

Click an image to exclude it, or click it again to include it. The "Exclude
area" and "Include area" buttons on the map do the same for every image in a
rectangle dragged on the map. Each change is sent to Python as the trigger
value ``selection``: ``{"keys": [image key, ...], "include": bool}``, where an
image key is its path relative to the mission folder (see
:func:`imageryupload.gui.app.image_key`).

The map is drawn once and then updated in place, so it keeps its zoom and
position when images are excluded or the page is redrawn.
"""

from __future__ import annotations

import functools
import hashlib
import json
import pathlib as pl
from collections.abc import Callable
from typing import Any

import streamlit as st

STATIC_DIR = pl.Path(__file__).with_name("static")
MAP_HEIGHT = 560
BASE_MAPS = {
    "Satellite": {
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/"
        "MapServer/tile/{z}/{y}/{x}",
        "attribution": "Imagery &copy; Esri, Maxar, Earthstar Geographics and the GIS "
        "User Community",
        "maxNativeZoom": 19,
    },
    "Streets": {
        "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "attribution": "&copy; <a href=\"https://www.openstreetmap.org/copyright\" "
        "target=\"_blank\">OpenStreetMap</a> contributors",
        "maxNativeZoom": 19,
    },
}

_CSS = """
.iu-map { width: 100%; border-radius: 8px; }
.iu-map.leaflet-container { font-family: "Source Sans Pro", "Segoe UI", sans-serif; }
.iu-map .leaflet-tooltip { font-size: 13px; line-height: 1.35; }
.iu-map .iu-label {
  font-size: 13px; font-weight: 600; color: #191919;
  background: rgba(255, 255, 255, 0.92); border: none; padding: 2px 6px;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.4);
}
.iu-map .iu-label::before { display: none; }
.iu-map .iu-tools { background: #fff; border-radius: 4px; padding: 4px; font-size: 13px; }
.iu-map .iu-tools button {
  display: block; width: 100%; margin: 2px 0; padding: 4px 8px; cursor: pointer;
  font: inherit; color: #191919; background: #fff;
  border: 1px solid #bbb; border-radius: 4px; text-align: left;
}
.iu-map .iu-tools button:hover { background: #f0f0f0; }
.iu-map .iu-tools button.iu-armed { background: #191919; color: #fff; border-color: #191919; }
.iu-map .iu-tools .iu-count { padding: 4px 2px 0; color: #333; }
.iu-map.iu-selecting { cursor: crosshair; }
"""

_JS = """
const L = window.L;
const instances = new WeakMap();
const esc = (text) => String(text).replace(/[&<>"']/g,
  (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[c]);

function style(colour, included) {
  return included
    ? { radius: 4.5, color: "#ffffff", weight: 1, fillColor: colour, fillOpacity: 1, opacity: 0.9 }
    : { radius: 5, color: colour, weight: 2.5, fillColor: "#191919", fillOpacity: 0.6,
        opacity: 1 };
}

function createMap(element, data) {
  const map = L.map(element, { zoomSnap: 0.5, preferCanvas: true, boxZoom: false });
  const baseLayers = {};
  for (const [name, base] of Object.entries(data.baseMaps)) {
    baseLayers[name] = L.tileLayer(base.url, {
      attribution: base.attribution, maxNativeZoom: base.maxNativeZoom, maxZoom: 22,
    });
  }
  baseLayers[Object.keys(baseLayers)[0]].addTo(map);
  L.control.layers(baseLayers, null, { collapsed: false }).addTo(map);
  L.control.scale({ imperial: false }).addTo(map);

  const inst = { map, element, markers: new Map(), layout: null, excludedKey: null,
                 points: L.featureGroup(), labels: L.layerGroup(), armed: null };
  inst.hover = L.tooltip({ direction: "top", offset: [0, -6] });

  inst.points.on("mouseover", (e) => {
    const info = e.layer.info;
    inst.hover.setLatLng(e.layer.getLatLng()).setContent(
      `<b>${esc(info.name)}</b><br>${esc(info.mission)}<br>${esc(info.folder)}` +
      (info.time ? `<br>${esc(info.time)}` : "") +
      `<br><i>${info.included ? "Included" : "Excluded"}: click to ` +
      `${info.included ? "exclude" : "include"}</i>`
    ).addTo(map);
  });
  inst.points.on("mouseout", () => inst.hover.remove());
  inst.points.on("click", (e) => {
    if (inst.armed) return;
    setIncluded(inst, [e.layer], !e.layer.info.included);
    inst.hover.remove();
  });

  const Tools = L.Control.extend({
    options: { position: "topleft" },
    onAdd() {
      const box = L.DomUtil.create("div", "iu-tools leaflet-bar");
      L.DomEvent.disableClickPropagation(box);
      L.DomEvent.disableScrollPropagation(box);
      inst.buttons = {};
      for (const [mode, text, title] of [
        ["exclude", "Exclude area", "Drag a rectangle on the map to exclude every image in it"],
        ["include", "Include area", "Drag a rectangle on the map to include every image in it"],
      ]) {
        const button = L.DomUtil.create("button", "", box);
        button.type = "button";
        button.textContent = text;
        button.title = title;
        L.DomEvent.on(button, "click", () => arm(inst, inst.armed === mode ? null : mode));
        inst.buttons[mode] = button;
      }
      inst.count = L.DomUtil.create("div", "iu-count", box);
      return box;
    },
  });
  new Tools().addTo(map);

  // Dragging a rectangle while an area tool is armed.
  map.on("mousedown", (e) => {
    if (!inst.armed) return;
    inst.start = e.latlng;
    inst.rectangle = L.rectangle(L.latLngBounds(e.latlng, e.latlng), {
      color: inst.armed === "exclude" ? "#ec4647" : "#008a17", weight: 2, fillOpacity: 0.1,
      interactive: false,
    }).addTo(map);
  });
  map.on("mousemove", (e) => {
    if (inst.rectangle) inst.rectangle.setBounds(L.latLngBounds(inst.start, e.latlng));
  });
  const finish = (e) => {
    if (!inst.rectangle) return;
    // Browsers merge quick mouse moves, so the last one may not be where the
    // button was released.
    const bounds = L.latLngBounds(inst.start, map.mouseEventToLatLng(e));
    inst.rectangle.remove();
    inst.rectangle = null;
    const inside = [...inst.markers.values()].filter((m) => bounds.contains(m.getLatLng()));
    setIncluded(inst, inside, inst.armed === "include");
    arm(inst, null);
  };
  const cancel = (e) => {
    if (e.key === "Escape" && inst.armed) {
      if (inst.rectangle) { inst.rectangle.remove(); inst.rectangle = null; }
      arm(inst, null);
    }
  };
  // On the document, so a drag that ends outside the map still finishes.
  document.addEventListener("mouseup", finish);
  document.addEventListener("keydown", cancel);
  inst.removeListeners = () => {
    document.removeEventListener("mouseup", finish);
    document.removeEventListener("keydown", cancel);
  };
  inst.points.addTo(map);
  inst.labels.addTo(map);
  return inst;
}

function arm(inst, mode) {
  inst.armed = mode;
  for (const [name, button] of Object.entries(inst.buttons)) {
    button.classList.toggle("iu-armed", name === mode);
  }
  inst.element.classList.toggle("iu-selecting", Boolean(mode));
  if (mode) inst.map.dragging.disable(); else inst.map.dragging.enable();
}

function updateCount(inst) {
  let included = 0;
  for (const marker of inst.markers.values()) if (marker.info.included) included += 1;
  inst.count.textContent =
    `${included.toLocaleString()} of ${inst.markers.size.toLocaleString()} images included`;
}

function setIncluded(inst, markers, include) {
  const changed = markers.filter((m) => m.info.included !== include);
  if (!changed.length) return;
  for (const marker of changed) {
    marker.info.included = include;
    marker.setStyle(style(marker.info.colour, include));
  }
  updateCount(inst);
  inst.setTriggerValue("selection", { keys: changed.map((m) => m.info.key), include });
}

function draw(inst, data) {
  const excluded = new Set(data.excluded);
  if (inst.layout === data.layout) {
    // Same images: only their state has changed.
    for (const marker of inst.markers.values()) {
      const included = !excluded.has(marker.info.key);
      if (marker.info.included !== included) {
        marker.info.included = included;
        marker.setStyle(style(marker.info.colour, included));
      }
    }
    updateCount(inst);
    return;
  }
  const bounds = data.missions.flatMap((m) => m.images.map((image) => [image[0], image[1]]));
  // The map needs a view before anything can be drawn on it.
  const missionIds = data.missions.map((m) => m.id).join("\\n");
  if (bounds.length && inst.fittedTo !== missionIds) {
    inst.map.fitBounds(bounds, { padding: [40, 40], maxZoom: 18 });
    inst.fittedTo = missionIds;
  }
  inst.points.clearLayers();
  inst.labels.clearLayers();
  inst.markers.clear();
  for (const mission of data.missions) {
    for (const [lat, lon, flight, name, time] of mission.images) {
      const key = `${mission.flights[flight]}/${name}`;
      const included = !excluded.has(key);
      const marker = L.circleMarker([lat, lon], style(mission.colour, included));
      marker.info = { key, name, time, included, colour: mission.colour, mission: mission.id,
                      folder: mission.flights[flight] };
      inst.markers.set(key, marker);
      inst.points.addLayer(marker);
    }
    if (mission.label) {
      L.tooltip({ permanent: true, direction: "top", offset: [0, -12], className: "iu-label",
                  interactive: false })
        .setLatLng(mission.label).setContent(esc(mission.id)).addTo(inst.labels);
    }
  }
  inst.layout = data.layout;
  updateCount(inst);
}

export default function (component) {
  const { data, parentElement, setTriggerValue } = component;
  const element = parentElement.querySelector(".iu-map");
  element.style.height = `${data.height}px`;
  let inst = instances.get(parentElement);
  if (!inst) {
    inst = createMap(element, data);
    instances.set(parentElement, inst);
  }
  inst.setTriggerValue = setTriggerValue;
  draw(inst, data);
  return () => {
    inst.removeListeners();
    inst.map.remove();
    instances.delete(parentElement);
  };
}
"""


@functools.cache
def _leaflet() -> tuple[str, str]:
    css = (STATIC_DIR / "leaflet.css").read_text(encoding="utf-8")
    js = (STATIC_DIR / "leaflet.js").read_text(encoding="utf-8")
    js = js.replace("//# sourceMappingURL=leaflet.js.map", "")
    # Run Leaflet as a plain script would, even if the page has a module
    # loader: it then sets window.L.
    return css, f"(function (exports, module, define) {{\n{js}\n}}).call(globalThis);\n"


@functools.cache
def _component() -> Callable[..., Any]:
    css, leaflet = _leaflet()
    return st.components.v2.component(
        "imageryupload.image_map",
        html='<div class="iu-map"></div>',
        css=css + _CSS,
        js=leaflet + _JS,
        # Leaflet measures and positions its elements in the page itself.
        isolate_styles=False,
    )


def map_data(missions: list[dict[str, Any]], excluded: set[str],
             height: int = MAP_HEIGHT) -> dict[str, Any]:
    """The data the map draws.

    ``missions`` is a list of ``{"id", "colour", "flights", "images", "label"}``:
    ``flights`` lists flight folder names, ``images`` is a list of
    ``[latitude, longitude, flight index, file path within the flight, time]``
    and ``label`` is where the mission's name goes (``[lat, lon]`` or None).
    ``excluded`` holds image keys; only those on the map are sent.
    """
    layout = hashlib.sha256(
        json.dumps(missions, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    shown = {
        f"{mission['flights'][image[2]]}/{image[3]}"
        for mission in missions for image in mission["images"]
    }
    return {
        "missions": missions,
        "excluded": sorted(excluded & shown),
        "layout": layout,
        "baseMaps": BASE_MAPS,
        "height": height,
    }


def image_map(data: dict[str, Any], *, key: str, on_selection: Callable[[], None]) -> Any:
    """Draw the map; ``on_selection`` runs when images are excluded or included,
    and can read the change from ``st.session_state[key]["selection"]``."""
    return _component()(key=key, data=data, height=data["height"],
                        on_selection_change=on_selection)

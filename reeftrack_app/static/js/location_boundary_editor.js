(function (global) {
    'use strict';

    var TILE_URL = 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}';
    var TILE_ATTRIBUTION = 'Tiles &copy; Esri &mdash; Source: Esri, DeLorme, NAVTEQ, USGS';
    var DEFAULT_CENTER = [12.8797, 121.7740];

    function initLocationBoundaryEditor(options) {
        var modalEl = document.getElementById(options.modalId);
        var form = document.getElementById(options.formId);
        var mapEl = document.getElementById(options.mapId);
        if (!modalEl || !form || !mapEl || typeof L === 'undefined') return null;

        var hidden = form.querySelector('[name="boundary_json"]');
        var drawBtn = document.getElementById(options.drawBtnId);
        var finishBtn = document.getElementById(options.finishBtnId);
        var clearBtn = document.getElementById(options.clearBtnId);
        var statusEl = document.getElementById(options.statusId);
        var clearCheckbox = options.clearCheckboxId
            ? document.getElementById(options.clearCheckboxId)
            : null;
        var coordsInput = options.coordsInputId
            ? document.getElementById(options.coordsInputId)
            : null;
        var boundaryData = options.boundaryData || {};

        var map = null;
        var currentLayer = null;
        var draftLayer = null;
        var previewLayer = null;
        var draftPoints = [];
        var drawing = false;

        function setStatus(message, cls) {
            if (!statusEl) return;
            statusEl.className = 'form-text ' + (cls || 'text-muted');
            statusEl.textContent = message || '';
        }

        function ensureMap() {
            if (map) return map;
            map = L.map(mapEl, {
                scrollWheelZoom: true,
                center: DEFAULT_CENTER,
                zoom: 6
            });
            L.tileLayer(TILE_URL, {
                attribution: TILE_ATTRIBUTION,
                maxZoom: 18,
                maxNativeZoom: 16
            }).addTo(map);
            map.on('click', function (e) {
                if (drawing) addPoint(e.latlng);
            });
            return map;
        }

        function removeLayer(layer) {
            if (layer && map) map.removeLayer(layer);
        }

        function parseCoordinateText(text) {
            var lines = text.split(/\r?\n/);
            var points = [];
            for (var i = 0; i < lines.length; i++) {
                var line = lines[i].trim();
                if (!line) continue;
                var parts = line.split(/[\s,]+/).filter(function (part) {
                    return part !== '';
                });
                if (parts.length < 2) {
                    throw new Error('Line ' + (i + 1) + ' must be "latitude, longitude".');
                }
                var lat = parseFloat(parts[0]);
                var lng = parseFloat(parts[1]);
                if (isNaN(lat) || isNaN(lng)) {
                    throw new Error('Line ' + (i + 1) + ' contains an invalid number.');
                }
                if (lat < -90 || lat > 90) {
                    throw new Error('Line ' + (i + 1) + ': latitude must be between -90 and 90.');
                }
                if (lng < -180 || lng > 180) {
                    throw new Error('Line ' + (i + 1) + ': longitude must be between -180 and 180.');
                }
                points.push([lat, lng]);
            }
            if (points.length < 3) {
                throw new Error('Enter at least 3 coordinate pairs to form a boundary.');
            }
            return points;
        }

        function polygonFromPoints(points) {
            var ring = points.map(function (point) { return point.slice(); });
            var first = ring[0];
            var last = ring[ring.length - 1];
            if (first[0] !== last[0] || first[1] !== last[1]) ring.push(first.slice());
            return {
                type: 'Polygon',
                coordinates: [ring.map(function (point) { return [point[1], point[0]]; })]
            };
        }

        function clearPreview() {
            if (previewLayer) {
                removeLayer(previewLayer);
                previewLayer = null;
            }
        }

        function previewCoordinates() {
            if (!map || !coordsInput) return;
            var text = coordsInput.value.trim();
            if (!text) {
                clearPreview();
                setStatus('');
                return;
            }
            if (drawing || draftPoints.length) {
                clearDraft();
            }
            clearPreview();
            var points;
            try {
                points = parseCoordinateText(text);
            } catch (err) {
                setStatus(err.message, 'text-danger');
                return;
            }
            previewLayer = L.layerGroup().addTo(map);
            var polygon = L.polygon(points, {
                color: '#6f42c1',
                weight: 3,
                fillColor: '#6f42c1',
                fillOpacity: 0.15
            }).addTo(previewLayer);
            points.forEach(function (point) {
                L.circleMarker(point, {
                    radius: 4,
                    color: '#fff',
                    weight: 1.5,
                    fillColor: '#6f42c1',
                    fillOpacity: 1
                }).addTo(previewLayer);
            });
            try {
                var bounds = polygon.getBounds();
                if (bounds && bounds.isValid()) {
                    map.fitBounds(bounds, { padding: [25, 25], maxZoom: 14 });
                }
            } catch (e) {}
            setStatus(
                'Coordinates preview loaded (' + points.length +
                ' points). Save to apply.',
                'text-success'
            );
        }

        function clearDraft() {
            draftPoints = [];
            drawing = false;
            if (draftLayer) {
                removeLayer(draftLayer);
                draftLayer = null;
            }
            if (hidden) hidden.value = '';
            if (finishBtn) finishBtn.disabled = true;
            setStatus('');
        }

        function redrawDraft() {
            if (!map) return;
            if (draftLayer) removeLayer(draftLayer);
            draftLayer = L.layerGroup().addTo(map);
            draftPoints.forEach(function (point) {
                L.circleMarker(point, {
                    radius: 5,
                    color: '#fff',
                    weight: 1.5,
                    fillColor: '#dc3545',
                    fillOpacity: 1
                }).addTo(draftLayer);
            });
            if (draftPoints.length > 1) {
                L.polyline(draftPoints, {
                    color: '#dc3545',
                    weight: 3,
                    dashArray: '6 4'
                }).addTo(draftLayer);
            }
        }

        function addPoint(latlng) {
            draftPoints.push([latlng.lat, latlng.lng]);
            redrawDraft();
            if (finishBtn) finishBtn.disabled = draftPoints.length < 3;
            setStatus(
                'Boundary draft: ' + draftPoints.length +
                ' point(s). Add at least 3, then click Finish Boundary.',
                'text-muted'
            );
        }

        function startDrawing() {
            if (!map) return;
            clearDraft();
            clearPreview();
            if (coordsInput) coordsInput.value = '';
            drawing = true;
            setStatus('Click the map to add boundary corners. Add at least 3 points, then click Finish Boundary.', 'text-danger');
        }

        function finishDrawing() {
            if (draftPoints.length < 3) {
                setStatus('Add at least 3 points to finish the boundary.', 'text-danger');
                return;
            }
            drawing = false;
            var geojson = polygonFromPoints(draftPoints);
            if (hidden) hidden.value = JSON.stringify(geojson);

            if (draftLayer) removeLayer(draftLayer);
            draftLayer = L.layerGroup().addTo(map);
            L.polygon(draftPoints, {
                color: '#dc3545',
                weight: 3,
                fillColor: '#dc3545',
                fillOpacity: 0.15
            }).addTo(draftLayer);
            draftPoints.forEach(function (point) {
                L.circleMarker(point, {
                    radius: 5,
                    color: '#fff',
                    weight: 1.5,
                    fillColor: '#dc3545',
                    fillOpacity: 1
                }).addTo(draftLayer);
            });

            if (finishBtn) finishBtn.disabled = true;
            setStatus('New boundary set (' + draftPoints.length + ' points). Save Changes to apply it.', 'text-success');
        }

        function renderCurrent(info) {
            if (currentLayer) {
                removeLayer(currentLayer);
                currentLayer = null;
            }
            var boundary = info.boundary;
            if (boundary) {
                currentLayer = L.geoJSON(boundary, {
                    style: {
                        color: '#0d6efd',
                        weight: 2.5,
                        opacity: 0.95,
                        fillColor: '#0d6efd',
                        fillOpacity: 0.10
                    }
                }).addTo(map);
                try {
                    var bounds = currentLayer.getBounds();
                    if (bounds && bounds.isValid()) {
                        map.fitBounds(bounds, { padding: [25, 25], maxZoom: 14 });
                    }
                } catch (e) {}
                setStatus('Existing boundary loaded. Draw a new boundary to replace it, or check Remove existing boundary.', 'text-muted');
                return;
            }
            if (info.lat !== null && info.lat !== undefined && info.lng !== null && info.lng !== undefined) {
                currentLayer = L.circleMarker([info.lat, info.lng], {
                    radius: 9,
                    color: '#0d6efd',
                    weight: 2,
                    fillColor: '#ffc107',
                    fillOpacity: 1
                }).addTo(map).bindTooltip('Current coordinates', { direction: 'top', offset: [0, -8] });
                map.setView([info.lat, info.lng], 12);
                setStatus('No boundary is set. Coordinates are shown as a marker. Draw a boundary to add one.', 'text-muted');
                return;
            }
            map.setView(DEFAULT_CENTER, 6);
            setStatus('No boundary or coordinates are set yet. Draw a boundary on the map.', 'text-muted');
        }

        if (drawBtn) drawBtn.addEventListener('click', startDrawing);
        if (finishBtn) finishBtn.addEventListener('click', finishDrawing);
        if (coordsInput) coordsInput.addEventListener('input', previewCoordinates);
        if (clearBtn) {
            clearBtn.addEventListener('click', function () {
                clearDraft();
                clearPreview();
                if (coordsInput) coordsInput.value = '';
                setStatus('Drawing cleared. The existing boundary is kept unless you check Remove existing boundary.', 'text-muted');
            });
        }
        if (clearCheckbox) {
            clearCheckbox.addEventListener('change', function () {
                if (!map || !currentLayer) return;
                if (this.checked) {
                    removeLayer(currentLayer);
                } else if (!map.hasLayer(currentLayer)) {
                    currentLayer.addTo(map);
                }
            });
        }

        form.addEventListener('submit', function (event) {
            if (!coordsInput) return;
            var text = coordsInput.value.trim();
            if (!text) return;
            var fileInput = form.querySelector('[name="geometry_file"]');
            if (fileInput && fileInput.files && fileInput.files.length) return;
            var points;
            try {
                points = parseCoordinateText(text);
            } catch (err) {
                event.preventDefault();
                setStatus(err.message, 'text-danger');
                coordsInput.focus();
                return;
            }
            if (hidden) hidden.value = JSON.stringify(polygonFromPoints(points));
        });

        modalEl.addEventListener('show.bs.modal', function (event) {
            var btn = event.relatedTarget;
            clearDraft();
            clearPreview();
            if (coordsInput) coordsInput.value = '';
            if (clearCheckbox) clearCheckbox.checked = false;
            if (!btn) {
                modalEl._boundaryInfo = { boundary: null, lat: null, lng: null };
                return;
            }
            var id = btn.getAttribute('data-id');
            var lat = btn.getAttribute('data-lat');
            var lng = btn.getAttribute('data-lng');
            modalEl._boundaryInfo = {
                boundary: id ? boundaryData[id] : null,
                lat: lat === '' || lat === null ? null : parseFloat(lat),
                lng: lng === '' || lng === null ? null : parseFloat(lng)
            };
        });

        modalEl.addEventListener('shown.bs.modal', function () {
            ensureMap();
            map.invalidateSize();
            renderCurrent(modalEl._boundaryInfo || {});
        });

        return {
            map: function () { return map; },
            clear: clearDraft
        };
    }

    global.initLocationBoundaryEditor = initLocationBoundaryEditor;
})(window);

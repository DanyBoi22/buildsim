(() => {
    "use strict";

    let pollTimer = null;
    let activeJobId = null;

    // Shared Tier 2 GIS Inspector state
    const CORE_ALKIS_COLUMNS = new Set([
        "identifier",
        "gebaeudefunktion",
        "grundflaeche",
        "grundflaeche_uom",
        "baujahr",
        "elec_value",
        "elec_high_confidence",
        "solar_pvarea_value",
        "retrofit",
        "real_elec_kwh",
    ]);

    const FILTER_OPERATORS = [
        ["eq", "== (equals)"],
        ["neq", "!= (not equals)"],
        ["gt", "> (greater than)"],
        ["gte", ">= (at least)"],
        ["lt", "< (less than)"],
        ["lte", "<= (at most)"],
        ["contains", "contains (text)"],
        ["in", "in (comma list)"],
        ["not_null", "is not null"],
        ["is_null", "is null"],
    ];

    const inspectorState = {
        sourcePath: null,
        page: 1,
        totalPages: 1,
        columns: [],
        selectedColumns: [],
        spatialExtent: null,
        availableSpatialProviders: [],
    };

    // ------------------ Utilities ------------------

    function showToast(message, isError = false) {
        const el = document.getElementById("global-toast");
        if (!el) {
            return;
        }
        el.textContent = message;
        el.className = `toast ${isError ? "toast-err" : "toast-ok"}`;
        clearTimeout(el._timer);
        el._timer = setTimeout(() => el.classList.add("hidden"), 5000);
    }

    async function apiJson(url, options = {}) {
        const resp = await fetch(url, options);
        const contentType = resp.headers.get("content-type") || "";
        const data = contentType.includes("application/json") ? await resp.json() : await resp.text();
        if (!resp.ok) {
            const detail = typeof data === "object" && data !== null && data.detail ? data.detail : String(data);
            throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
        }
        return data;
    }

    function escapeHtml(val) {
        return String(val ?? "")
            .replaceAll("&", "&amp;")
            .replaceAll("<", "&lt;")
            .replaceAll(">", "&gt;")
            .replaceAll('"', "&quot;");
    }

    function renderDataTable(rows, columns = null) {
        if (!Array.isArray(rows) || rows.length === 0) {
            return '<p class="hint">No rows returned.</p>';
        }
        const cols = columns || Object.keys(rows[0]);
        const head = cols.map((c) => `<th>${escapeHtml(c)}</th>`).join("");
        const body = rows
            .map((r) => `<tr>${cols.map((c) => `<td>${escapeHtml(r[c] ?? "")}</td>`).join("")}</tr>`)
            .join("");
        return `<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
    }

    function populateSelect(selector, items, valueKey, labelFn, includeEmpty = false) {
        document.querySelectorAll(selector).forEach((selectEl) => {
            const prev = selectEl.value;
            selectEl.innerHTML = "";
            if (includeEmpty) {
                const opt = document.createElement("option");
                opt.value = "";
                opt.textContent = "-- None --";
                selectEl.appendChild(opt);
            }
            if (!items || items.length === 0) {
                if (!includeEmpty) {
                    const opt = document.createElement("option");
                    opt.value = "";
                    opt.textContent = "-- No files available --";
                    selectEl.appendChild(opt);
                }
                return;
            }
            items.forEach((item) => {
                const opt = document.createElement("option");
                opt.value = item[valueKey];
                opt.textContent = labelFn(item);
                selectEl.appendChild(opt);
            });
            if (prev && Array.from(selectEl.options).some((o) => o.value === prev)) {
                selectEl.value = prev;
            }
        });
    }

    function getCheckedValues(containerId) {
        return Array.from(document.querySelectorAll(`#${containerId} input[type="checkbox"]:checked`)).map(
            (cb) => cb.value
        );
    }

    function deduplicateByPath(items) {
        const seen = new Map();
        (items || []).forEach((item) => {
            if (item && item.rel_path && !seen.has(item.rel_path)) {
                seen.set(item.rel_path, item);
            }
        });
        return Array.from(seen.values()).sort((a, b) => String(a.rel_path).localeCompare(String(b.rel_path)));
    }

    // ------------------ Workspace Refresh ------------------

    async function refreshWorkspace() {
        try {
            const artifacts = await apiJson("/api/pipelines/artifacts");
            const rawGis = artifacts.raw_gis || [];
            const filteredGis = artifacts.filtered_gis || [];
            const inspectable =
                Array.isArray(artifacts.inspectable_gis) && artifacts.inspectable_gis.length > 0
                    ? artifacts.inspectable_gis
                    : deduplicateByPath([...rawGis, ...filteredGis]);

            // Pipeline GIS selectors include raw, filtered, and any spatial file in data/ (excluding XML/CSV)
            const extraSpatial = inspectable.filter((f) => {
                const lower = String(f.name || "").toLowerCase();
                return !lower.endsWith(".xml") && !lower.endsWith(".csv");
            });
            const allGis = deduplicateByPath([
                ...rawGis,
                ...filteredGis.filter((f) => !String(f.name || "").toLowerCase().endsWith(".csv")),
                ...extraSpatial,
            ]);

            // Populate pipeline GIS selects first, then override #inspect-source (.select-inspectable) with full list
            populateSelect(".select-gis-all", allGis, "rel_path", (f) => `${f.rel_path} (${f.size_kb} KB)`);
            populateSelect(".select-inspectable", inspectable, "rel_path", (f) => `${f.rel_path} (${f.size_kb} KB)`);
            populateSelect(".select-profiles", artifacts.profiles || [], "rel_path", (f) => f.name);
            populateSelect(".select-scenarios", artifacts.scenarios || [], "rel_path", (f) => f.name);
            populateSelect(".select-env", artifacts.env_files || [], "rel_path", (f) => f.name, true);
            populateSelect(
                ".select-simulated",
                artifacts.simulated_scenarios || [],
                "scenario_name",
                (s) => `${s.scenario_name} (${s.building_files} bldgs)`
            );

            const badges = document.getElementById("workspace-badges");
            if (badges) {
                badges.textContent =
                    `Inspectable Data: ${inspectable.length} | ` +
                    `Raw GIS: ${rawGis.length} | ` +
                    `Filtered GIS: ${filteredGis.length} | ` +
                    `Profiles: ${(artifacts.profiles || []).length} | ` +
                    `Scenarios: ${(artifacts.scenarios || []).length} | ` +
                    `Simulated: ${(artifacts.simulated_scenarios || []).length}`;
            }

            renderInventory(artifacts, inspectable);
            await refreshJobs();
        } catch (err) {
            console.error("Workspace refresh failed:", err);
            showToast(`Workspace refresh failed: ${err.message}`, true);
        }
    }

    function renderInventory(artifacts, inspectable) {
        const rawGis = artifacts.raw_gis || [];
        const filteredGis = artifacts.filtered_gis || [];
        const coveredPaths = new Set([...rawGis, ...filteredGis].map((f) => f.rel_path));
        const otherInspectable = (inspectable || []).filter((f) => !coveredPaths.has(f.rel_path));

        const groups = [
            ["Raw GIS (data/raw)", rawGis, true],
            ["Filtered / Synthetic GIS (data/interim/filtered_gis)", filteredGis, true],
            ...(otherInspectable.length > 0 ? [["Other GIS / XML in data/", otherInspectable, true]] : []),
            ["District Profiles (data/interim/profiles)", artifacts.profiles || [], false],
            ["Scenarios (data/interim/scenarios)", artifacts.scenarios || [], false],
            ["Evaluations (data/results/evaluations)", artifacts.evaluations || [], false],
        ];
        const html = groups
            .map(([title, items, canInspect]) => {
                if (items.length === 0) {
                    return `<div class="inv-group"><h3>${escapeHtml(title)}</h3><div class="hint">Empty</div></div>`;
                }
                const rows = items
                    .map(
                        (f) =>
                            `<div class="inv-item">` +
                            `<span title="${escapeHtml(f.rel_path)}">${escapeHtml(f.rel_path)} (${f.size_kb} KB)</span>` +
                            `<span class="inv-item-actions">` +
                            `${canInspect ? `<button type="button" class="btn btn-secondary btn-sm btn-inv-inspect" data-path="${escapeHtml(f.rel_path)}">Inspect</button>` : ""}` +
                            `<a href="/api/results/download?path=${encodeURIComponent(f.rel_path)}" target="_blank">Download</a>` +
                            `</span>` +
                            `</div>`
                    )
                    .join("");
                return `<div class="inv-group"><h3>${escapeHtml(title)}</h3>${rows}</div>`;
            })
            .join("");

        const container = document.getElementById("inventory-list");
        if (!container) {
            return;
        }
        container.innerHTML = html;

        container.querySelectorAll(".btn-inv-inspect").forEach((btn) => {
            btn.addEventListener("click", () => {
                openDatasetInInspector(btn.dataset.path);
            });
        });
    }

    // ------------------ Tabs & Sub-Tabs ------------------

    function activateTabAndSubtab(tabId, subtabId = null) {
        document.querySelectorAll(".tab-btn").forEach((b) => {
            b.classList.toggle("active", b.dataset.tab === tabId);
        });
        document.querySelectorAll(".tab-panel").forEach((p) => {
            p.classList.toggle("active", p.id === tabId);
        });

        if (subtabId) {
            const parentPanel = document.getElementById(tabId);
            if (parentPanel) {
                parentPanel.querySelectorAll(".subtab-btn").forEach((b) => {
                    b.classList.toggle("active", b.dataset.subtab === subtabId);
                });
                parentPanel.querySelectorAll(".subtab-panel").forEach((p) => {
                    p.classList.toggle("active", p.id === subtabId);
                });
            }
        }
    }

    function initTabs() {
        document.querySelectorAll(".tab-btn").forEach((btn) => {
            btn.addEventListener("click", () => {
                activateTabAndSubtab(btn.dataset.tab);
            });
        });

        document.querySelectorAll(".subtab-btn").forEach((btn) => {
            btn.addEventListener("click", () => {
                const parentPanel = btn.closest(".tab-panel");
                if (!parentPanel) {
                    return;
                }
                parentPanel.querySelectorAll(".subtab-btn").forEach((b) => b.classList.remove("active"));
                parentPanel.querySelectorAll(".subtab-panel").forEach((p) => p.classList.remove("active"));
                btn.classList.add("active");
                const target = document.getElementById(btn.dataset.subtab);
                if (target) {
                    target.classList.add("active");
                }
                // Auto-populate inspector dropdown if switched before initial fetch completed
                if (btn.dataset.subtab === "subtab-gis-inspect") {
                    const sel = document.getElementById("inspect-source");
                    if (sel && sel.options.length === 0) {
                        refreshWorkspace();
                    }
                }
            });
        });
    }

    function selectSimulatedScenario(scenarioName) {
        if (!scenarioName) {
            return;
        }
        document.querySelectorAll(".select-simulated").forEach((selectEl) => {
            if (Array.from(selectEl.options).some((o) => o.value === scenarioName)) {
                selectEl.value = scenarioName;
            }
        });
    }

    // ------------------ Tier 2 GIS Inspector & Tier 3 Spatial Slot ------------------

    function openDatasetInInspector(relPath) {
        activateTabAndSubtab("tab-gis-prep", "subtab-gis-inspect");
        const selectEl = document.getElementById("inspect-source");
        if (selectEl && Array.from(selectEl.options).some((o) => o.value === relPath)) {
            selectEl.value = relPath;
        }
        resetInspectorForNewFile();
        runDatasetInspect(1, true);
    }

    function resetInspectorForNewFile() {
        inspectorState.page = 1;
        inspectorState.columns = [];
        inspectorState.selectedColumns = [];
        const filtersBody = document.getElementById("inspect-filters-body");
        if (filtersBody) {
            filtersBody.innerHTML = "";
        }
        updateFilterSyncLabels();
    }

    function getInspectorSelectedColumns() {
        const boxes = Array.from(document.querySelectorAll("#inspect-schema-table input.inspect-col-cb"));
        if (boxes.length === 0) {
            return null;
        }
        return boxes.filter((cb) => cb.checked).map((cb) => cb.value);
    }

    function getInspectorAttributeFilters() {
        const rows = Array.from(document.querySelectorAll("#inspect-filters-body .filter-row"));
        const filters = [];
        rows.forEach((row) => {
            const column = row.querySelector(".attr-col").value;
            const operator = row.querySelector(".attr-op").value;
            const rawVal = row.querySelector(".attr-val").value.trim();
            if (!column) {
                return;
            }
            if (operator === "is_null" || operator === "not_null") {
                filters.push({ column, operator, value: null });
            } else if (rawVal.length > 0) {
                filters.push({ column, operator, value: rawVal });
            }
        });
        return filters;
    }

    function updateFilterSyncLabels() {
        const activeFilters = getInspectorAttributeFilters();
        const selectedCols = getInspectorSelectedColumns();
        const nonGeomTotal = inspectorState.columns.filter((c) => !c.is_geometry).length;

        const filterCountEl = document.getElementById("filter-sync-filter-count");
        if (filterCountEl) {
            filterCountEl.textContent = `${activeFilters.length} active`;
        }
        const colCountEl = document.getElementById("filter-sync-col-count");
        if (colCountEl) {
            if (!selectedCols || selectedCols.length === 0 || selectedCols.length === nonGeomTotal) {
                colCountEl.textContent = "all";
            } else {
                colCountEl.textContent = `${selectedCols.length} / ${nonGeomTotal} cols`;
            }
        }
    }

    function addAttributeFilterRow(defaults = {}) {
        const nonGeom = inspectorState.columns.filter((c) => !c.is_geometry);
        if (nonGeom.length === 0) {
            showToast("Inspect a dataset first to load available columns.", true);
            return;
        }

        const row = document.createElement("div");
        row.className = "filter-row";

        const colOpts = nonGeom
            .map(
                (c) =>
                    `<option value="${escapeHtml(c.name)}" ${c.name === defaults.column ? "selected" : ""}>` +
                    `${escapeHtml(c.name)} (${escapeHtml(c.dtype)})</option>`
            )
            .join("");

        const opOpts = FILTER_OPERATORS.map(
            ([val, label]) =>
                `<option value="${val}" ${val === (defaults.operator || "eq") ? "selected" : ""}>${escapeHtml(label)}</option>`
        ).join("");

        row.innerHTML = `
            <select class="attr-col">${colOpts}</select>
            <select class="attr-op">${opOpts}</select>
            <input type="text" class="attr-val" placeholder="Value (or comma list for 'in')" value="${escapeHtml(defaults.value ?? "")}">
            <button type="button" class="btn btn-danger btn-remove-filter">X</button>
        `;

        const opSelect = row.querySelector(".attr-op");
        const valInput = row.querySelector(".attr-val");

        const toggleValueDisabled = () => {
            const noVal = opSelect.value === "is_null" || opSelect.value === "not_null";
            valInput.disabled = noVal;
            if (noVal) {
                valInput.value = "";
            }
            updateFilterSyncLabels();
        };

        opSelect.addEventListener("change", toggleValueDisabled);
        valInput.addEventListener("input", updateFilterSyncLabels);
        row.querySelector(".attr-col").addEventListener("change", updateFilterSyncLabels);
        row.querySelector(".btn-remove-filter").addEventListener("click", () => {
            row.remove();
            updateFilterSyncLabels();
        });

        toggleValueDisabled();
        document.getElementById("inspect-filters-body").appendChild(row);
    }

    function populateColumnDatalist(columns) {
        const dl = document.getElementById("inspect-column-datalist");
        if (!dl) {
            return;
        }
        dl.innerHTML = columns
            .filter((c) => !c.is_geometry)
            .map((c) => `<option value="${escapeHtml(c.name)}"></option>`)
            .join("");
    }

    function renderInspectorSchema(data) {
        const nonGeomCount = data.columns.filter((c) => !c.is_geometry).length;
        document.getElementById("inspect-col-summary").textContent =
            `${data.selected_columns.length} / ${nonGeomCount} attribute columns selected`;

        const profileNote = document.getElementById("inspect-profile-note");
        if (data.profile_sample_size > 0) {
            profileNote.textContent = data.profile_sampled
                ? `Profiles computed on first ${data.profile_sample_size.toLocaleString()} rows (bounded for speed)`
                : `Exact column profiles across all ${data.profile_sample_size.toLocaleString()} rows`;
        } else {
            profileNote.textContent = "";
        }

        const selectedSet = new Set(data.selected_columns);
        const rowsHtml = data.columns
            .map((col) => {
                const checkboxCell = col.is_geometry
                    ? '<span class="tag-geom">geom</span>'
                    : `<input type="checkbox" class="inspect-col-cb" value="${escapeHtml(col.name)}" ${selectedSet.has(col.name) ? "checked" : ""}>`;
                const nullText =
                    col.null_rate_pct !== null && col.null_rate_pct !== undefined
                        ? `${col.null_rate_pct}% (${col.null_count ?? 0})`
                        : "-";
                const rangeText =
                    col.min_val !== null && col.min_val !== undefined
                        ? `${col.min_val} .. ${col.max_val}`
                        : "-";
                const sampleText =
                    Array.isArray(col.sample_values) && col.sample_values.length > 0
                        ? col.sample_values.map((v) => String(v)).join(", ")
                        : "-";

                return (
                    `<tr>` +
                    `<td>${checkboxCell}</td>` +
                    `<td><strong>${escapeHtml(col.name)}</strong></td>` +
                    `<td><code>${escapeHtml(col.dtype)}</code></td>` +
                    `<td>${escapeHtml(nullText)}</td>` +
                    `<td>${escapeHtml(col.unique_count ?? "-")}</td>` +
                    `<td>${escapeHtml(rangeText)}</td>` +
                    `<td class="sample-cell" title="${escapeHtml(sampleText)}">${escapeHtml(sampleText)}</td>` +
                    `</tr>`
                );
            })
            .join("");

        const wrap = document.getElementById("inspect-schema-table");
        wrap.innerHTML =
            `<table><thead><tr>` +
            `<th>Show</th><th>Column</th><th>Type</th><th>Nulls</th><th>Unique</th><th>Min .. Max</th><th>Sample Values</th>` +
            `</tr></thead><tbody>${rowsHtml}</tbody></table>`;

        wrap.querySelectorAll("input.inspect-col-cb").forEach((cb) => {
            cb.addEventListener("change", () => {
                const count = getInspectorSelectedColumns().length;
                document.getElementById("inspect-col-summary").textContent =
                    `${count} / ${nonGeomCount} attribute columns selected`;
                updateFilterSyncLabels();
            });
        });

        document.getElementById("inspect-schema-details").classList.remove("hidden");
        document.getElementById("inspect-filters-section").classList.remove("hidden");
    }

    function renderInspectorMetaAndSpatial(data) {
        const metaEl = document.getElementById("inspect-meta");
        const kpis = [
            ["Format / Engine", `${data.file_format} (${data.engine})`],
            ["CRS", data.crs || "None"],
            ["Total Rows", data.total_rows !== null ? data.total_rows.toLocaleString() : "Streaming"],
            ["Matched Rows", data.filtered_rows.toLocaleString()],
            ["Columns", data.columns.length],
            ["Geometry", data.has_geometry ? (data.geometry_type || data.geometry_column) : "None"],
        ];
        metaEl.innerHTML = kpis
            .map(
                ([label, val]) =>
                    `<div class="kpi-card"><div class="kpi-label">${escapeHtml(label)}</div>` +
                    `<div class="kpi-value">${escapeHtml(val)}</div></div>`
            )
            .join("");
        metaEl.classList.remove("hidden");

        // Populate Tier 3 spatial map slot metadata attributes
        const extent = data.spatial_extent || {};
        const providers = data.available_spatial_providers || [];
        const statusEl = document.getElementById("inspect-map-status");
        statusEl.textContent =
            providers.length > 0
                ? `Active provider(s): ${providers.join(", ")}`
                : "Metadata ready; no Tier 3 spatial renderer plugin registered yet.";

        const mapMetaEl = document.getElementById("inspect-map-meta");
        const bboxWgs = extent.bbox_wgs84 ? `[${extent.bbox_wgs84.join(", ")}]` : "Unavailable";
        const bboxNat = extent.bbox_native ? `[${extent.bbox_native.join(", ")}]` : "Unavailable";
        const centerWgs = extent.center_wgs84 ? `[${extent.center_wgs84.join(", ")}]` : "Unavailable";

        mapMetaEl.innerHTML =
            `<span><strong>WGS84 BBox:</strong> <code>${escapeHtml(bboxWgs)}</code></span>` +
            `<span><strong>Center (lon, lat):</strong> <code>${escapeHtml(centerWgs)}</code></span>` +
            `<span><strong>Native BBox:</strong> <code>${escapeHtml(bboxNat)}</code></span>`;

        const canvas = document.getElementById("inspect-map-canvas");
        canvas.dataset.sourcePath = inspectorState.sourcePath || "";
        canvas.dataset.crs = extent.crs || "";
        canvas.dataset.bboxWgs84 = extent.bbox_wgs84 ? JSON.stringify(extent.bbox_wgs84) : "";
        canvas.dataset.centerWgs84 = extent.center_wgs84 ? JSON.stringify(extent.center_wgs84) : "";
    }

    async function runDatasetInspect(page = 1, includeProfiles = false) {
        const sourceEl = document.getElementById("inspect-source");
        const sourcePath = sourceEl ? sourceEl.value : "";
        if (!sourcePath) {
            showToast("Select a GIS, Parquet, XML, or CSV file to inspect.", true);
            return;
        }

        const isNewFile = inspectorState.sourcePath !== sourcePath;
        if (isNewFile) {
            inspectorState.sourcePath = sourcePath;
            resetInspectorForNewFile();
            includeProfiles = true;
        }

        const pageSize = parseInt(document.getElementById("inspect-page-size").value, 10) || 50;
        const selectedColumns = isNewFile ? null : getInspectorSelectedColumns();
        if (selectedColumns !== null && selectedColumns.length === 0) {
            showToast("Select at least one non-geometry column.", true);
            return;
        }

        const attributeFilters = getInspectorAttributeFilters();
        const payload = {
            source_path: sourcePath,
            page,
            page_size: pageSize,
            selected_columns: selectedColumns,
            attribute_filters: attributeFilters.length > 0 ? attributeFilters : null,
            include_profiles: includeProfiles,
            include_rows: true,
        };

        try {
            const data = await apiJson("/api/pipelines/gis/inspect", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload),
            });

            inspectorState.page = data.page;
            inspectorState.totalPages = data.total_pages;
            inspectorState.selectedColumns = data.selected_columns;
            inspectorState.spatialExtent = data.spatial_extent;
            inspectorState.availableSpatialProviders = data.available_spatial_providers || [];

            if (includeProfiles || inspectorState.columns.length === 0) {
                inspectorState.columns = data.columns;
                renderInspectorSchema(data);
                populateColumnDatalist(data.columns);
            }

            renderInspectorMetaAndSpatial(data);
            updateFilterSyncLabels();

            // Render paginated table
            const startIdx = data.filtered_rows === 0 ? 0 : (data.page - 1) * data.page_size + 1;
            const endIdx = Math.min(data.page * data.page_size, data.filtered_rows);
            document.getElementById("inspect-page-info").textContent =
                `Page ${data.page} of ${data.total_pages} (showing ${startIdx}-${endIdx} of ${data.filtered_rows.toLocaleString()} matched rows)`;
            document.getElementById("inspect-page-jump").value = String(data.page);
            document.getElementById("inspect-page-jump").max = String(data.total_pages);
            document.getElementById("btn-page-prev").disabled = data.page <= 1;
            document.getElementById("btn-page-next").disabled = data.page >= data.total_pages;
            document.getElementById("inspect-pager").classList.remove("hidden");

            document.getElementById("inspect-table-wrap").innerHTML = renderDataTable(
                data.rows,
                data.selected_columns
            );
            showToast(`Inspected ${data.file_name} (${data.filtered_rows.toLocaleString()} matched rows)`);
        } catch (err) {
            showToast(`Inspect error: ${err.message}`, true);
        }
    }

    function initInspector() {
        const inspectSource = document.getElementById("inspect-source");
        if (!inspectSource) {
            return;
        }

        inspectSource.addEventListener("change", () => {
            inspectorState.sourcePath = null;
            resetInspectorForNewFile();
        });

        document.getElementById("btn-run-inspect").addEventListener("click", () => {
            runDatasetInspect(1, true);
        });

        document.getElementById("btn-apply-inspect").addEventListener("click", () => {
            runDatasetInspect(1, false);
        });

        document.getElementById("btn-apply-filters").addEventListener("click", () => {
            runDatasetInspect(1, false);
        });

        document.getElementById("btn-add-attr-filter").addEventListener("click", () => {
            addAttributeFilterRow();
        });

        document.getElementById("btn-clear-attr-filters").addEventListener("click", () => {
            document.getElementById("inspect-filters-body").innerHTML = "";
            updateFilterSyncLabels();
            if (inspectorState.sourcePath) {
                runDatasetInspect(1, false);
            }
        });

        document.getElementById("btn-cols-all").addEventListener("click", () => {
            document.querySelectorAll("#inspect-schema-table input.inspect-col-cb").forEach((cb) => {
                cb.checked = true;
            });
            updateFilterSyncLabels();
            if (inspectorState.sourcePath) {
                runDatasetInspect(1, false);
            }
        });

        document.getElementById("btn-cols-core").addEventListener("click", () => {
            let matchedAny = false;
            document.querySelectorAll("#inspect-schema-table input.inspect-col-cb").forEach((cb) => {
                const keep = CORE_ALKIS_COLUMNS.has(cb.value);
                cb.checked = keep;
                if (keep) matchedAny = true;
            });
            if (!matchedAny) {
                showToast("No standard ALKIS core columns matched; keeping selection empty.", true);
                return;
            }
            updateFilterSyncLabels();
            if (inspectorState.sourcePath) {
                runDatasetInspect(1, false);
            }
        });

        document.getElementById("btn-cols-none").addEventListener("click", () => {
            document.querySelectorAll("#inspect-schema-table input.inspect-col-cb").forEach((cb) => {
                cb.checked = false;
            });
            updateFilterSyncLabels();
        });

        document.getElementById("btn-page-prev").addEventListener("click", () => {
            if (inspectorState.page > 1) {
                runDatasetInspect(inspectorState.page - 1, false);
            }
        });

        document.getElementById("btn-page-next").addEventListener("click", () => {
            if (inspectorState.page < inspectorState.totalPages) {
                runDatasetInspect(inspectorState.page + 1, false);
            }
        });

        document.getElementById("btn-page-go").addEventListener("click", () => {
            const target = parseInt(document.getElementById("inspect-page-jump").value, 10);
            if (!Number.isNaN(target) && target >= 1) {
                runDatasetInspect(Math.min(target, inspectorState.totalPages), false);
            }
        });

        document.getElementById("btn-toggle-map-slot").addEventListener("click", () => {
            document.getElementById("inspect-map-slot").classList.toggle("hidden");
        });

        document.getElementById("btn-request-spatial-preview").addEventListener("click", async () => {
            const sourcePath = document.getElementById("inspect-source").value;
            if (!sourcePath) {
                showToast("Select a GIS dataset first.", true);
                return;
            }
            const filters = getInspectorAttributeFilters();
            const payload = {
                source_path: sourcePath,
                bbox: inspectorState.spatialExtent ? inspectorState.spatialExtent.bbox_wgs84 : null,
                filters: filters.length > 0 ? filters : null,
            };

            try {
                const res = await apiJson("/api/pipelines/gis/spatial-preview", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                const canvas = document.getElementById("inspect-map-canvas");
                if (res.image_data_uri) {
                    canvas.innerHTML = `<img src="${escapeHtml(res.image_data_uri)}" alt="Spatial Map Preview">`;
                } else {
                    canvas.innerHTML = `<pre>${escapeHtml(JSON.stringify(res, null, 2))}</pre>`;
                }
            } catch (err) {
                showToast(`Spatial preview: ${err.message}`, true);
            }
        });

        document.getElementById("btn-sync-from-inspector").addEventListener("click", () => {
            const currentSource = document.getElementById("inspect-source").value;
            const filterSource = document.getElementById("filter-source");
            if (currentSource && Array.from(filterSource.options).some((o) => o.value === currentSource)) {
                filterSource.value = currentSource;
            }
            const outNameEl = document.getElementById("filter-output-name");
            if (currentSource && outNameEl.value.trim().length === 0) {
                const stem = currentSource.split("/").pop().replace(/\.[^.]+$/, "");
                outNameEl.value = `${stem}_filtered`;
            }
            const filters = getInspectorAttributeFilters();
            document.getElementById("filter-use-inspector-filters").checked = filters.length > 0;
            const selCols = getInspectorSelectedColumns();
            const nonGeomTotal = inspectorState.columns.filter((c) => !c.is_geometry).length;
            document.getElementById("filter-use-inspector-columns").checked =
                Boolean(selCols && selCols.length > 0 && selCols.length < nonGeomTotal);
            updateFilterSyncLabels();
            showToast("Synced source file, columns, and attribute filters from Inspector");
        });
    }

    // ------------------ GIS Upload, Filtering & Conversion ------------------

    function initTab1() {
        initInspector();

        document.getElementById("form-upload").addEventListener("submit", async (e) => {
            e.preventDefault();
            const fileInput = document.getElementById("upload-file");
            if (!fileInput.files || fileInput.files.length === 0) {
                showToast("Select a file to upload.", true);
                return;
            }
            const formData = new FormData();
            formData.append("file", fileInput.files[0]);
            formData.append("target_bucket", document.getElementById("upload-bucket").value);

            try {
                const res = await apiJson("/api/pipelines/upload", { method: "POST", body: formData });
                const out = document.getElementById("upload-output");
                out.innerHTML = `Uploaded <strong>${escapeHtml(res.rel_path)}</strong> (${res.size_kb} KB).`;
                out.classList.remove("hidden");
                fileInput.value = "";
                showToast(`Uploaded ${res.name}`);
                await refreshWorkspace();
            } catch (err) {
                showToast(`Upload error: ${err.message}`, true);
            }
        });

        document.getElementById("form-gis-filter").addEventListener("submit", async (e) => {
            e.preventDefault();
            const limitRaw = document.getElementById("filter-limit-rows").value;
            const archetypes = getCheckedValues("filter-archetypes");
            const useInspectorFilters = document.getElementById("filter-use-inspector-filters").checked;
            const useInspectorCols = document.getElementById("filter-use-inspector-columns").checked;
            const activeFilters = useInspectorFilters ? getInspectorAttributeFilters() : [];
            const selectedCols = useInspectorCols ? getInspectorSelectedColumns() : null;

            const payload = {
                source_path: document.getElementById("filter-source").value,
                output_name: document.getElementById("filter-output-name").value,
                output_format: document.getElementById("filter-output-format").value,
                require_electricity: document.getElementById("filter-req-elec").checked,
                elec_col: document.getElementById("filter-elec-col").value,
                elec_unit_to_kwh: parseFloat(document.getElementById("filter-elec-mult").value),
                only_high_confidence: document.getElementById("filter-high-conf").checked,
                preserve_solar_column: document.getElementById("filter-keep-solar").checked,
                target_archetypes: archetypes.length > 0 ? archetypes : null,
                attribute_filters: activeFilters.length > 0 ? activeFilters : null,
                selected_columns: selectedCols && selectedCols.length > 0 ? selectedCols : null,
                limit_rows: limitRaw ? parseInt(limitRaw, 10) : null,
                random_sample: document.getElementById("filter-random-sample").checked,
                seed: parseInt(document.getElementById("filter-seed").value || "42", 10),
            };

            try {
                const res = await apiJson("/api/pipelines/gis/filter", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                const out = document.getElementById("gis-filter-output");
                const attrSegment =
                    res.attribute_filtered_rows !== undefined
                        ? ` -> Attribute: ${res.attribute_filtered_rows}`
                        : "";
                out.innerHTML =
                    `<p>Saved <strong>${escapeHtml(res.saved_path)}</strong> | ` +
                    `Initial: ${res.initial_rows} -> Residential: ${res.residential_valid_rows} -> ` +
                    `Archetype: ${res.archetype_filtered_rows}${attrSegment} -> Final: <strong>${res.final_rows}</strong> ` +
                    `<a href="/api/results/download?path=${encodeURIComponent(res.saved_path)}">Download</a></p>` +
                    `<div class="table-wrap">${renderDataTable(res.preview, res.columns)}</div>`;
                out.classList.remove("hidden");
                showToast(`Saved ${res.final_rows} filtered building(s)`);
                await refreshWorkspace();
            } catch (err) {
                showToast(`GIS filter error: ${err.message}`, true);
            }
        });

        document.getElementById("form-gis-preprocess").addEventListener("submit", async (e) => {
            e.preventDefault();
            const scenName = document.getElementById("prep-scenario-name").value.trim();
            const payload = {
                source_path: document.getElementById("prep-source").value,
                scenario_name: scenName || null,
                retrofit: parseInt(document.getElementById("prep-retrofit").value, 10),
                pv_field: document.getElementById("prep-pv-field").value.trim() || "solar_pvarea_value",
                heater: document.getElementById("prep-heater").value.trim() || "HP",
                dhw_heater: document.getElementById("prep-dhw-heater").value.trim() || "EH_DHW",
            };

            try {
                const res = await apiJson("/api/pipelines/gis/preprocess", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                const out = document.getElementById("gis-preprocess-output");
                out.innerHTML = `<pre>${escapeHtml(JSON.stringify(res, null, 2))}</pre>`;
                out.classList.remove("hidden");
                showToast(`Created scenario ${res.scenario_name} (${res.building_count} buildings)`);
                await refreshWorkspace();
            } catch (err) {
                showToast(`Preprocessing error: ${err.message}`, true);
            }
        });
    }

    // ------------------ Profiling & Synthetic Districts ------------------

    function initTab2() {
        document.getElementById("form-profiler").addEventListener("submit", async (e) => {
            e.preventDefault();
            const borderRaw = document.getElementById("prof-border-json").value.trim();
            let borderPoly = null;
            if (borderRaw.length > 0) {
                try {
                    borderPoly = JSON.parse(borderRaw);
                } catch (parseErr) {
                    showToast(`Invalid border polygon JSON: ${parseErr.message}`, true);
                    return;
                }
            }

            const payload = {
                source_path: document.getElementById("prof-source").value,
                district_name: document.getElementById("prof-district-name").value.trim(),
                border_polygon: borderPoly,
            };

            try {
                const res = await apiJson("/api/pipelines/synthetic/profile", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                const out = document.getElementById("profiler-output");
                out.innerHTML =
                    `<p>Saved profile: <strong>${escapeHtml(res.profile_path)}</strong></p>` +
                    `<pre>${escapeHtml(JSON.stringify(res.profile, null, 2))}</pre>`;
                out.classList.remove("hidden");
                showToast("District profile created");
                await refreshWorkspace();
            } catch (err) {
                showToast(`Profiler error: ${err.message}`, true);
            }
        });

        document.getElementById("form-synth-gen").addEventListener("submit", async (e) => {
            e.preventDefault();
            const seedRaw = document.getElementById("synth-seed").value;
            const payload = {
                profile_path: document.getElementById("synth-profile").value,
                district_name: document.getElementById("synth-name").value.trim(),
                n_buildings: parseInt(document.getElementById("synth-count").value, 10),
                seed: seedRaw !== "" ? parseInt(seedRaw, 10) : null,
                only_dg_supported: document.getElementById("synth-dg-only").checked,
                default_retrofit: parseInt(document.getElementById("synth-retrofit").value, 10),
                include_solar_defaults: document.getElementById("synth-solar").checked,
                also_create_scenario: document.getElementById("synth-also-scenario").checked,
            };

            try {
                const res = await apiJson("/api/pipelines/synthetic/generate", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                const out = document.getElementById("synth-output");
                out.innerHTML = `<pre>${escapeHtml(JSON.stringify(res, null, 2))}</pre>`;
                out.classList.remove("hidden");
                showToast(`Generated ${res.building_count} synthetic buildings`);
                await refreshWorkspace();
            } catch (err) {
                showToast(`Synthetic generation error: ${err.message}`, true);
            }
        });
    }

    // ------------------ User-Defined Scenario Builder ------------------

    function createUserGroupRow(defaults = {}) {
        const c = window.PLATFORM_CONSTANTS;
        const tr = document.createElement("tr");

        const archOpts = c.dgTypes
            .map((t) => `<option value="${t}" ${t === (defaults.building || "MFH") ? "selected" : ""}>${t}</option>`)
            .join("");
        const retOpts = c.retrofitLevels
            .map((r) => `<option value="${r.code}" ${r.code === (defaults.retrofit ?? 0) ? "selected" : ""}>${r.code}</option>`)
            .join("");

        tr.innerHTML = `
            <td><input type="number" class="g-count" min="1" value="${defaults.count ?? 5}" style="width:65px"></td>
            <td><select class="g-building">${archOpts}</select></td>
            <td>
                <select class="g-age-mode">
                    <option value="year" selected>Year</option>
                    <option value="epoch">TABULA Epoch</option>
                </select>
            </td>
            <td><input type="text" class="g-age-val" value="${defaults.year ?? 1970}" style="width:85px"></td>
            <td>
                <select class="g-area-mode">
                    <option value="real_ground_area_m2" selected>Footprint (real)</option>
                    <option value="reference_area_m2">DG Reference</option>
                </select>
            </td>
            <td><input type="number" class="g-area-val" step="any" min="1" value="${defaults.area ?? 300}" style="width:90px"></td>
            <td><select class="g-retrofit">${retOpts}</select></td>
            <td><input type="text" class="g-heater" value="${defaults.heater ?? "HP"}" style="width:80px"></td>
            <td><input type="number" class="g-pv" step="any" min="0" value="${defaults.pv ?? 0}" style="width:80px"></td>
            <td><input type="number" class="g-gamma" step="any" min="-180" max="180" value="${defaults.gamma ?? 0}" style="width:75px"></td>
            <td><button type="button" class="btn btn-danger btn-remove-row">X</button></td>
        `;
        tr.querySelector(".btn-remove-row").addEventListener("click", () => tr.remove());
        return tr;
    }

    function initTab3() {
        const tbody = document.getElementById("user-groups-body");
        tbody.appendChild(createUserGroupRow({ count: 5, building: "MFH", year: 1965, area: 320 }));

        document.getElementById("btn-add-group").addEventListener("click", () => {
            tbody.appendChild(createUserGroupRow({ count: 3, building: "SFH", year: 1980, area: 120 }));
        });

        document.getElementById("form-user-scenario").addEventListener("submit", async (e) => {
            e.preventDefault();
            const rows = Array.from(tbody.querySelectorAll("tr"));
            if (rows.length === 0) {
                showToast("Add at least one building group.", true);
                return;
            }

            const buildings = rows.map((tr) => {
                const ageMode = tr.querySelector(".g-age-mode").value;
                const ageVal = tr.querySelector(".g-age-val").value.trim();
                const areaMode = tr.querySelector(".g-area-mode").value;
                const areaVal = parseFloat(tr.querySelector(".g-area-val").value);
                const pvVal = parseFloat(tr.querySelector(".g-pv").value || "0");

                const spec = {
                    count: parseInt(tr.querySelector(".g-count").value, 10),
                    building: tr.querySelector(".g-building").value,
                    retrofit: parseInt(tr.querySelector(".g-retrofit").value, 10),
                    heater: tr.querySelector(".g-heater").value.trim() || "HP",
                    gamma_pv: parseFloat(tr.querySelector(".g-gamma").value || "0"),
                };
                if (ageMode === "year") {
                    spec.year = parseInt(ageVal, 10);
                } else {
                    spec.tabula_epoch = ageVal.toUpperCase();
                }
                spec[areaMode] = areaVal;
                if (pvVal > 0) {
                    spec.pv_area_m2 = pvVal;
                }
                return spec;
            });

            const payload = {
                scenario_name: document.getElementById("user-scenario-name").value.trim(),
                buildings,
            };

            try {
                const res = await apiJson("/api/pipelines/user-scenario/build", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                const out = document.getElementById("user-scenario-output");
                out.innerHTML = `<pre>${escapeHtml(JSON.stringify(res, null, 2))}</pre>`;
                out.classList.remove("hidden");
                showToast(`Built scenario ${res.scenario_name} (${res.building_count} buildings)`);
                await refreshWorkspace();
            } catch (err) {
                showToast(`User scenario error: ${err.message}`, true);
            }
        });
    }

    // ------------------ Simulation Runner ------------------

    async function refreshJobs() {
        try {
            const jobs = await apiJson("/api/simulation/jobs");
            const container = document.getElementById("sim-jobs-list");
            if (!container) {
                return;
            }
            if (!jobs || jobs.length === 0) {
                container.innerHTML = '<p class="hint">No simulation jobs submitted yet.</p>';
                return;
            }
            container.innerHTML = "";
            let anyRunning = false;

            jobs.forEach((job) => {
                if (job.status === "queued" || job.status === "running") {
                    anyRunning = true;
                }
                const div = document.createElement("div");
                div.className = "job-card";
                div.innerHTML =
                    `<div><strong>${escapeHtml(job.scenario_name)}</strong> ` +
                    `<span class="hint">(${escapeHtml(job.job_id)})</span>` +
                    `${job.error ? `<div style="color:#b82c2c;font-size:0.78rem">${escapeHtml(job.error)}</div>` : ""}</div>` +
                    `<span class="status-pill status-${escapeHtml(job.status)}">${escapeHtml(job.status)}</span>`;
                div.addEventListener("click", () => {
                    renderJobSummary(job);
                    if (job.status === "completed") {
                        selectSimulatedScenario(job.scenario_name);
                    }
                });
                container.appendChild(div);

                if (activeJobId === job.job_id && job.status === "completed") {
                    const completedScenario = job.scenario_name;
                    renderJobSummary(job);
                    activeJobId = null;
                    refreshWorkspace().then(() => selectSimulatedScenario(completedScenario));
                }
            });

            if (anyRunning && !pollTimer) {
                pollTimer = setInterval(refreshJobs, 2000);
            } else if (!anyRunning && pollTimer) {
                clearInterval(pollTimer);
                pollTimer = null;
            }
        } catch (err) {
            console.error(err);
        }
    }

    function renderJobSummary(job) {
        const box = document.getElementById("sim-summary-table");
        if (!job.result || !Array.isArray(job.result.building_summaries)) {
            box.innerHTML = `<p class="hint">Job ${escapeHtml(job.job_id)} status: ${escapeHtml(job.status)}.</p>`;
            return;
        }
        box.innerHTML = renderDataTable(job.result.building_summaries);
    }

    function initTab4() {
        document.getElementById("form-sim-run").addEventListener("submit", async (e) => {
            e.preventDefault();
            const seedRaw = document.getElementById("sim-seed").value;
            const envVal = document.getElementById("sim-env").value;
            const payload = {
                scenario_path: document.getElementById("sim-scenario").value,
                env_path: envVal || null,
                generate_pv: document.getElementById("sim-gen-pv").checked,
                seed: seedRaw !== "" ? parseInt(seedRaw, 10) : null,
            };

            try {
                const job = await apiJson("/api/simulation/run", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                activeJobId = job.job_id;
                showToast(`Queued simulation job ${job.job_id}`);
                await refreshJobs();
            } catch (err) {
                showToast(`Simulation error: ${err.message}`, true);
            }
        });
    }

    // ------------------ Results & Evaluation ------------------

    function initTab5() {
        document.getElementById("btn-load-annual").addEventListener("click", async () => {
            const scenario = document.getElementById("res-scenario").value;
            if (!scenario) {
                showToast("Select a simulated scenario first.", true);
                return;
            }
            try {
                const data = await apiJson(`/api/results/annual/${encodeURIComponent(scenario)}`);
                document.getElementById("res-annual-table").innerHTML =
                    `<p class="hint">Available timeseries columns: <code>${escapeHtml(data.available_columns.join(", "))}</code></p>` +
                    renderDataTable(data.rows);
                showToast(`Loaded ${data.building_count} building summaries`);
            } catch (err) {
                showToast(`Annual load error: ${err.message}`, true);
            }
        });

        document.getElementById("form-results-plot").addEventListener("submit", async (e) => {
            e.preventDefault();
            const scenario = document.getElementById("res-scenario").value;
            if (!scenario) {
                showToast("Select a simulated scenario first.", true);
                return;
            }
            const params = new URLSearchParams({
                plot_type: document.getElementById("res-plot-type").value,
                cols: document.getElementById("res-cols").value.trim(),
                freq: document.getElementById("res-freq").value,
            });
            const start = document.getElementById("res-start").value.trim();
            const end = document.getElementById("res-end").value.trim();
            if (start) params.set("start", start);
            if (end) params.set("end", end);
            params.set("_ts", String(Date.now()));

            const img = document.getElementById("res-plot-img");
            const box = document.getElementById("res-plot-container");
            img.onerror = () => {
                box.classList.add("hidden");
                showToast("Failed to render plot. Check scenario name, columns, and date range.", true);
            };
            img.onload = () => box.classList.remove("hidden");
            img.src = `/api/results/plot/${encodeURIComponent(scenario)}?${params.toString()}`;
        });

        document.getElementById("form-benchmark").addEventListener("submit", async (e) => {
            e.preventDefault();
            const archetypes = getCheckedValues("bench-archetypes");
            const payload = {
                scenario_name: document.getElementById("bench-scenario").value,
                real_gis_path: document.getElementById("bench-gis").value,
                elec_col: document.getElementById("bench-elec-col").value.trim() || "elec_value",
                elec_unit_to_kwh: parseFloat(document.getElementById("bench-elec-mult").value),
                only_high_confidence: document.getElementById("bench-high-conf").checked,
                target_archetypes: archetypes.length > 0 ? archetypes : null,
            };

            try {
                const res = await apiJson("/api/results/evaluate", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });

                const s = res.summary;
                const kpis = [
                    ["Matched Buildings", s.matched_buildings],
                    ["Total Real [kWh]", s.total_real_kwh],
                    ["Total Sim [kWh]", s.total_sim_kwh],
                    ["District Diff [%]", `${s.district_rel_diff_pct}%`],
                    ["MAE [kWh]", s.mae_kwh],
                    ["RMSE [kWh]", s.rmse_kwh],
                    ["MAPE [%]", `${s.mape_pct}%`],
                    ["Median Rel Err [%]", `${s.median_rel_err_pct}%`],
                ];
                const kpiEl = document.getElementById("bench-kpis");
                kpiEl.innerHTML = kpis
                    .map(
                        ([label, val]) =>
                            `<div class="kpi-card"><div class="kpi-label">${escapeHtml(label)}</div>` +
                            `<div class="kpi-value">${escapeHtml(val)}</div></div>`
                    )
                    .join("");
                kpiEl.classList.remove("hidden");

                const dlEl = document.getElementById("bench-downloads");
                dlEl.innerHTML =
                    `<a class="btn btn-secondary" href="/api/results/download?path=${encodeURIComponent(res.comparison_csv_path)}">Download Comparison CSV</a>` +
                    `<a class="btn btn-secondary" href="/api/results/download?path=${encodeURIComponent(res.summary_json_path)}">Download Summary JSON</a>`;
                dlEl.classList.remove("hidden");

                const img = document.getElementById("bench-plot-img");
                const plotBox = document.getElementById("bench-plot-container");
                img.onload = () => plotBox.classList.remove("hidden");
                img.src = `${res.plot_url}?title_prefix=${encodeURIComponent(archetypes.join(",") || "All")}&_ts=${Date.now()}`;

                document.getElementById("bench-table").innerHTML = renderDataTable(res.rows);
                showToast(`Benchmark matched ${s.matched_buildings} building(s)`);
                await refreshWorkspace();
            } catch (err) {
                showToast(`Benchmark error: ${err.message}`, true);
            }
        });
    }

    // ------------------ Bootstrap ------------------

    document.addEventListener("DOMContentLoaded", () => {
        initTabs();
        initTab1();
        initTab2();
        initTab3();
        initTab4();
        initTab5();
        const refreshBtn = document.getElementById("btn-refresh-all");
        if (refreshBtn) {
            refreshBtn.addEventListener("click", refreshWorkspace);
        }
        refreshWorkspace();
    });
})();

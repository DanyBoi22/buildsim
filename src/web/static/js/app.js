(() => {
    "use strict";

    let pollTimer = null;
    let activeJobId = null;

    // ------------------ Utilities ------------------

    function showToast(message, isError = false) {
        const el = document.getElementById("global-toast");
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

    // ------------------ Workspace Refresh ------------------

    async function refreshWorkspace() {
        try {
            const artifacts = await apiJson("/api/pipelines/artifacts");
            const allGis = [
                ...(artifacts.raw_gis || []),
                ...(artifacts.filtered_gis || []).filter((f) => !f.name.endsWith(".csv")),
            ];

            populateSelect(".select-gis-all", allGis, "rel_path", (f) => `${f.rel_path} (${f.size_kb} KB)`);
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
            badges.textContent =
                `Raw GIS: ${(artifacts.raw_gis || []).length} | ` +
                `Filtered GIS: ${(artifacts.filtered_gis || []).length} | ` +
                `Profiles: ${(artifacts.profiles || []).length} | ` +
                `Scenarios: ${(artifacts.scenarios || []).length} | ` +
                `Simulated: ${(artifacts.simulated_scenarios || []).length}`;

            renderInventory(artifacts);
            await refreshJobs();
        } catch (err) {
            showToast(`Workspace refresh failed: ${err.message}`, true);
        }
    }

    function renderInventory(artifacts) {
        const groups = [
            ["Raw GIS (data/raw)", artifacts.raw_gis || []],
            ["Filtered / Synthetic GIS (data/interim/filtered_gis)", artifacts.filtered_gis || []],
            ["District Profiles (data/interim/profiles)", artifacts.profiles || []],
            ["Scenarios (data/interim/scenarios)", artifacts.scenarios || []],
            ["Evaluations (data/results/evaluations)", artifacts.evaluations || []],
        ];
        const html = groups
            .map(([title, items]) => {
                if (items.length === 0) {
                    return `<div class="inv-group"><h3>${escapeHtml(title)}</h3><div class="hint">Empty</div></div>`;
                }
                const rows = items
                    .map(
                        (f) =>
                            `<div class="inv-item">` +
                            `<span>${escapeHtml(f.name)} (${f.size_kb} KB)</span>` +
                            `<a href="/api/results/download?path=${encodeURIComponent(f.rel_path)}" target="_blank">Download</a>` +
                            `</div>`
                    )
                    .join("");
                return `<div class="inv-group"><h3>${escapeHtml(title)}</h3>${rows}</div>`;
            })
            .join("");
        document.getElementById("inventory-list").innerHTML = html;
    }

    // ------------------ Tabs & Sub-Tabs ------------------

    function initTabs() {
        document.querySelectorAll(".tab-btn").forEach((btn) => {
            btn.addEventListener("click", () => {
                document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
                document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
                btn.classList.add("active");
                document.getElementById(btn.dataset.tab).classList.add("active");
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

    // ------------------ GIS Upload, Filtering & Conversion ------------------

    function initTab1() {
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
                out.innerHTML =
                    `<p>Saved <strong>${escapeHtml(res.saved_path)}</strong> | ` +
                    `Initial: ${res.initial_rows} -> Residential: ${res.residential_valid_rows} -> ` +
                    `Archetype: ${res.archetype_filtered_rows} -> Final: <strong>${res.final_rows}</strong> ` +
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
        document.getElementById("btn-refresh-all").addEventListener("click", refreshWorkspace);
        refreshWorkspace();
    });
})();

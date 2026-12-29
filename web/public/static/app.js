/* BSE Catalyst Desk — pure vanilla JS terminal client (Lightweight Charts v5.4.0) */
(() => {
  "use strict";

  const state = {
    mode: "all",
    pnlWindow: "24h",
    interval: "5m",
    blotterTab: "positions",
    wireFilter: "ALL",
    wireSearch: "",
    selectedScrip: null,
    selectedNewsId: null,
    data: null,
    chartData: null,
    hasAutoSelected: false,
    lastCandleFetchMs: 0,
  };

  let chart = null;
  let candleSeries = null;
  let volumeSeries = null;
  let activePriceLines = [];

  const el = (id) => document.getElementById(id);

  function fmtInr(v, signed = false) {
    if (v === null || v === undefined || !Number.isFinite(v)) return "—";
    const abs = Math.abs(v).toLocaleString("en-IN", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
    if (v < 0) return `-₹${abs}`;
    if (signed && v > 0) return `+₹${abs}`;
    return `₹${abs}`;
  }

  function fmtPx(v) {
    if (v === null || v === undefined || !Number.isFinite(v)) return "—";
    return v.toLocaleString("en-IN", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
  }

  function fmtPct(v) {
    if (v === null || v === undefined || !Number.isFinite(v)) return "—";
    const sign = v > 0 ? "+" : "";
    return `${sign}${v.toFixed(2)}%`;
  }

  function fmtCr(v) {
    if (v === null || v === undefined || !Number.isFinite(v)) return "—";
    return `₹${v.toFixed(2)} Cr`;
  }

  function clsBySign(v) {
    if (v === null || v === undefined || !Number.isFinite(v) || v === 0) return "";
    return v > 0 ? "val-up" : "val-down";
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // --- Lightweight Charts v5 Initialization ---
  function initChart() {
    const container = el("chart-container");
    if (!container || typeof LightweightCharts === "undefined") {
      if (el("chart-empty")) {
        el("chart-empty").textContent = "Chart library unavailable (check CDN access).";
      }
      return;
    }

    chart = LightweightCharts.createChart(container, {
      layout: {
        background: { type: LightweightCharts.ColorType.Solid, color: "#131722" },
        textColor: "#787B86",
        fontFamily: 'Consolas, "SF Mono", "Cascadia Mono", "Liberation Mono", monospace',
        fontSize: 11,
      },
      grid: {
        vertLines: { color: "#1E222D" },
        horzLines: { color: "#1E222D" },
      },
      crosshair: {
        mode: LightweightCharts.CrosshairMode.Normal,
        vertLine: { color: "#2A2E39", width: 1, labelBackgroundColor: "#1E222D" },
        horzLine: { color: "#2A2E39", width: 1, labelBackgroundColor: "#1E222D" },
      },
      rightPriceScale: {
        borderColor: "#2A2E39",
        scaleMargins: { top: 0.08, bottom: 0.22 },
      },
      timeScale: {
        borderColor: "#2A2E39",
        timeVisible: true,
        secondsVisible: false,
      },
      handleScroll: true,
      handleScale: true,
    });

    // v5 API: addSeries(CandlestickSeries / HistogramSeries, options)
    candleSeries = chart.addSeries(LightweightCharts.CandlestickSeries, {
      upColor: "#26A69A",
      downColor: "#EF5350",
      borderUpColor: "#26A69A",
      borderDownColor: "#EF5350",
      wickUpColor: "#26A69A",
      wickDownColor: "#EF5350",
      priceLineVisible: true,
      lastValueVisible: true,
    });

    volumeSeries = chart.addSeries(LightweightCharts.HistogramSeries, {
      priceFormat: { type: "volume" },
      priceScaleId: "",
      lastValueVisible: false,
      priceLineVisible: false,
    });
    volumeSeries.priceScale().applyOptions({
      scaleMargins: { top: 0.80, bottom: 0 },
    });

    const ro = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const { width, height } = entry.contentRect;
        if (width > 0 && height > 0) {
          chart.applyOptions({ width, height });
        }
      }
    });
    ro.observe(container);
  }

  function clearPriceLines() {
    if (!candleSeries) return;
    for (const line of activePriceLines) {
      try {
        candleSeries.removePriceLine(line);
      } catch (_err) {
        // ignore stale line references
      }
    }
    activePriceLines = [];
  }

  function applyTradePriceLines(scrip) {
    clearPriceLines();
    if (!candleSeries || !state.data || !scrip) return;

    // Prefer open trade for this scrip, else most recent closed trade
    const trades = (state.data.positions || []).filter((p) => p.scrip_code === scrip);
    if (trades.length === 0) return;
    const trade = trades.find((t) => t.status === "OPEN") || trades[0];

    if (Number.isFinite(trade.entry_price)) {
      activePriceLines.push(
        candleSeries.createPriceLine({
          price: trade.entry_price,
          color: "#2962FF",
          lineWidth: 1,
          lineStyle: LightweightCharts.LineStyle.Solid,
          axisLabelVisible: true,
          title: "ENTRY",
        })
      );
    }

    if (trade.status === "OPEN" && Number.isFinite(trade.stop_price)) {
      activePriceLines.push(
        candleSeries.createPriceLine({
          price: trade.stop_price,
          color: "#EF5350",
          lineWidth: 1,
          lineStyle: LightweightCharts.LineStyle.Dashed,
          axisLabelVisible: true,
          title: "STOP",
        })
      );
    }

    if (trade.status === "CLOSED" && Number.isFinite(trade.exit_price)) {
      activePriceLines.push(
        candleSeries.createPriceLine({
          price: trade.exit_price,
          color: "#D1D4DC",
          lineWidth: 1,
          lineStyle: LightweightCharts.LineStyle.Dotted,
          axisLabelVisible: true,
          title: "EXIT",
        })
      );
    }
  }

  async function loadCandles(scrip, fitContent = false) {
    if (!scrip) return;
    state.lastCandleFetchMs = Date.now();
    const overlay = el("chart-empty");

    // Populate PDF link & fallback header from wire/positions immediately
    const wireItem = (state.data?.wire || []).find(
      (w) => (state.selectedNewsId && w.news_id === state.selectedNewsId) || w.scrip_code === scrip
    );
    if (wireItem) {
      el("chart-company").textContent = wireItem.company_name;
      el("chart-scrip").textContent = `(${wireItem.scrip_code})`;
      el("chart-rev").textContent = wireItem.ttm_revenue_cr ? fmtCr(wireItem.ttm_revenue_cr) : "—";
      el("chart-turn").textContent = wireItem.avg_daily_turnover_cr
        ? `${fmtCr(wireItem.avg_daily_turnover_cr)}/d`
        : "—";
      setLinkState(el("chart-pdf-link"), wireItem.pdf_url);
    }

    try {
      const resp = await fetch(
        `/api/candles/${encodeURIComponent(scrip)}?interval=${encodeURIComponent(state.interval)}`,
        { credentials: "same-origin" }
      );
      if (scrip !== state.selectedScrip) return; // stale response guard

      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        if (candleSeries) candleSeries.setData([]);
        if (volumeSeries) volumeSeries.setData([]);
        clearPriceLines();
        if (overlay) {
          overlay.textContent = err.detail || `No ${state.interval} candle data for ${scrip}.`;
          overlay.classList.remove("hidden");
        }
        el("chart-ltp").textContent = "—";
        el("chart-chg").textContent = "—";
        el("chart-chg").className = "mono chart-chg";
        return;
      }

      const payload = await resp.json();
      if (scrip !== state.selectedScrip) return;

      state.chartData = payload;
      el("chart-company").textContent = payload.company_name || payload.symbol;
      el("chart-scrip").textContent = `${payload.symbol} (${payload.scrip_code})`;
      el("chart-ltp").textContent = fmtPx(payload.ltp);
      el("chart-chg").textContent = fmtPct(payload.day_change_pct);
      el("chart-chg").className = `mono chart-chg ${clsBySign(payload.day_change_pct)}`;
      el("chart-rev").textContent = payload.ttm_revenue_cr ? fmtCr(payload.ttm_revenue_cr) : "—";
      el("chart-turn").textContent = payload.avg_daily_turnover_cr
        ? `${fmtCr(payload.avg_daily_turnover_cr)}/d`
        : "—";

      if (candleSeries && volumeSeries && payload.candles && payload.candles.length > 0) {
        if (overlay) overlay.classList.add("hidden");
        candleSeries.setData(payload.candles);
        volumeSeries.setData(payload.volume || []);
        applyTradePriceLines(scrip);
        if (fitContent && chart) {
          chart.timeScale().fitContent();
        }
      } else if (overlay) {
        overlay.textContent = "No bars returned.";
        overlay.classList.remove("hidden");
      }
    } catch (_err) {
      if (overlay) {
        overlay.textContent = "Candle request failed.";
        overlay.classList.remove("hidden");
      }
    }
  }

  function setLinkState(anchor, url) {
    if (!anchor) return;
    if (url) {
      anchor.href = url;
      anchor.classList.remove("disabled");
    } else {
      anchor.href = "#";
      anchor.classList.add("disabled");
    }
  }

  // --- Rendering ---
  function renderTopBar(data) {
    const s = data.summary || {};
    const b = data.bot_status || {};

    el("ist-clock").textContent = `${b.ist_clock || "--:--:--"} IST`;
    const mkt = el("market-status");
    if (b.market_open) {
      mkt.textContent = "MARKET OPEN";
      mkt.className = "status-tag tag-open";
    } else {
      mkt.textContent = "MARKET CLOSED";
      mkt.className = "status-tag tag-muted";
    }

    const niftyEl = el("nifty-ticker");
    if (niftyEl) {
      const np = b.nifty_change_pct;
      if (np === null || np === undefined || !Number.isFinite(np)) {
        niftyEl.textContent = "NIFTY —";
        niftyEl.className = "status-tag tag-muted mono";
        niftyEl.title = "Nifty 50 unavailable (fail-open)";
      } else if (np < -1.0) {
        niftyEl.textContent = `NIFTY ${fmtPct(np)} PAUSED`;
        niftyEl.className = "status-tag mono val-down";
        niftyEl.style.borderColor = "#EF5350";
        niftyEl.title = "Nifty 50 below -1.0% — new longs paused";
      } else {
        niftyEl.textContent = `NIFTY ${fmtPct(np)}`;
        niftyEl.className = `status-tag mono ${np >= 0 ? "val-up" : "val-down"}`;
        niftyEl.style.borderColor = np >= 0 ? "#26A69A" : "#6b2d2c";
        niftyEl.title = "Nifty 50 intraday change vs previous close";
      }
    }

    el("stat-scanned").textContent = String(s.total_scanned ?? 0);
    el("stat-parsed").textContent = String(s.total_parsed ?? 0);
    el("stat-passed").textContent = String(s.total_passed ?? 0);

    const equityInr = s.equity_inr ?? 25000;
    const eqEl = el("stat-equity-inr");
    if (eqEl) {
      eqEl.textContent = fmtInr(equityInr, false);
    }

    const cashInr = s.available_cash_inr ?? 25000;
    const cashEl = el("stat-cash-inr");
    if (cashEl) {
      cashEl.textContent = fmtInr(cashInr, false);
    }

    const pnlReport = data.pnl;
    const winStats = pnlReport && pnlReport[state.pnlWindow] ? pnlReport[state.pnlWindow] : null;
    const pnlInr = winStats ? (winStats.net_pnl_inr ?? 0) : (s.total_net_pnl_inr ?? 0);
    const avgPct = winStats ? (winStats.net_return_pct ?? 0) : (s.avg_net_return_pct ?? 0);
    const pnlEl = el("stat-pnl-inr");
    pnlEl.textContent = fmtInr(pnlInr, true);
    pnlEl.className = `mono stat-val ${clsBySign(pnlInr)}`;

    const pctEl = el("stat-pnl-pct");
    pctEl.textContent = `(${fmtPct(avgPct)})`;
    pctEl.className = `mono stat-sub ${clsBySign(avgPct)}`;
    if (winStats) {
      const tip = `${state.pnlWindow.toUpperCase()} | ${winStats.trades} closed | WR ${winStats.win_rate_pct.toFixed(1)}%`;
      pnlEl.title = tip;
      pctEl.title = tip;
    }
  }

  function renderBlotter(data) {
    const s = data.summary || {};
    const positions = data.positions || [];
    const openRows = positions.filter((p) => p.status === "OPEN");
    const closedRows = positions.filter((p) => p.status === "CLOSED");

    el("tab-open-count").textContent = `(${openRows.length})`;
    el("tab-closed-count").textContent = `(${closedRows.length})`;
    el("blotter-meta").textContent = `WR: ${(s.win_rate_pct ?? 0).toFixed(1)}% | CLOSED: ${closedRows.length}`;

    const bTable = el("blotter-table");
    const dTable = el("drift-table");
    const rTable = el("rej-table");

    if (state.blotterTab === "drift") {
      bTable.classList.add("hidden");
      dTable.classList.remove("hidden");
      rTable.classList.remove("hidden");

      const driftBody = el("drift-tbody");
      driftBody.innerHTML = (s.drift || [])
        .map((d) => {
          const avg = d.avg_pct !== null ? fmtPct(d.avg_pct) : "N/A";
          const c = clsBySign(d.avg_pct);
          const status = d.count > 0 ? "ACTIVE" : "NO SAMPLES";
          return `
            <tr>
              <td class="mono">${escapeHtml(d.horizon)}</td>
              <td class="num ${c}">${avg}</td>
              <td class="num">${d.count}</td>
              <td class="mono muted-text">${status}</td>
            </tr>
          `;
        })
        .join("");

      const rejBody = el("rej-tbody");
      const reasons = s.top_rejection_reasons || [];
      const totalRejBase = Math.max(s.total_rejected || 0, 1);
      if (reasons.length === 0) {
        rejBody.innerHTML = `<tr class="empty-row"><td colspan="3">No rejections recorded.</td></tr>`;
      } else {
        rejBody.innerHTML = reasons
          .map((item) => {
            const share = ((item.count / totalRejBase) * 100).toFixed(1);
            return `
              <tr>
                <td class="mono">${escapeHtml(item.reason)}</td>
                <td class="num">${item.count}</td>
                <td class="num muted-text">${share}%</td>
              </tr>
            `;
          })
          .join("");
      }
      return;
    }

    bTable.classList.remove("hidden");
    dTable.classList.add("hidden");
    rTable.classList.add("hidden");

    const rows = state.blotterTab === "open" || state.blotterTab === "positions" ? openRows : closedRows;
    const tbody = el("blotter-tbody");
    if (rows.length === 0) {
      const msg =
        state.blotterTab === "closed" ? "No closed paper trades yet." : "No open positions.";
      tbody.innerHTML = `<tr class="empty-row"><td colspan="9">${msg}</td></tr>`;
      return;
    }

    tbody.innerHTML = rows
      .map((t) => {
        const selected = t.scrip_code === state.selectedScrip ? " selected" : "";
        const exitOrLtp = t.status === "OPEN" ? "OPEN" : fmtPx(t.exit_price);
        const grossCls = clsBySign(t.gross_pnl_pct);
        const netCls = clsBySign(t.net_pnl_pct);
        const reason = t.exit_reason || (t.status === "OPEN" ? `SL ${fmtPx(t.stop_price)}` : "—");
        return `
          <tr class="clickable${selected}" data-scrip="${escapeHtml(t.scrip_code)}" data-news="${escapeHtml(t.news_id)}">
            <td class="mono muted-text">${escapeHtml(t.entry_time_ist)}</td>
            <td><strong>${escapeHtml(t.symbol)}</strong> <span class="mono muted-text">${escapeHtml(t.scrip_code)}</span></td>
            <td class="num">${t.qty}</td>
            <td class="num">${fmtPx(t.entry_price)}</td>
            <td class="num">${exitOrLtp}</td>
            <td class="num ${grossCls}">${fmtPct(t.gross_pnl_pct)}</td>
            <td class="num ${netCls}">${fmtPct(t.net_pnl_pct)}</td>
            <td class="num ${netCls}">${fmtInr(t.net_pnl_inr, true)}</td>
            <td class="mono muted-text">${escapeHtml(reason)}</td>
          </tr>
        `;
      })
      .join("");
  }

  function getFilteredWire(data) {
    const wire = data.wire || [];
    const q = state.wireSearch.trim().toLowerCase();
    return wire.filter((w) => {
      if (state.wireFilter === "PASS" && w.status !== "PASS") return false;
      if (state.wireFilter === "ORDER_WIN" && w.catalyst_type !== "ORDER_WIN") return false;
      if (state.wireFilter === "REJECT" && w.status !== "REJECT") return false;
      if (q) {
        const hay = `${w.company_name} ${w.scrip_code} ${w.symbol || ""} ${w.catalyst_type}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  function renderWire(data) {
    const listEl = el("wire-list");
    const prevScrollTop = listEl.scrollTop;
    const rows = getFilteredWire(data);

    if (rows.length === 0) {
      listEl.innerHTML = `<div class="wire-empty">No matching filings.</div>`;
      return;
    }

    listEl.innerHTML = rows
      .map((w) => {
        const isSel = w.news_id === state.selectedNewsId;
        const valText = w.order_value_cr !== null ? `₹${w.order_value_cr.toFixed(1)} Cr` : "—";
        const ratioVal = w.annualized_ratio ?? w.order_to_rev_ratio;
        const revText =
          ratioVal !== null && Number.isFinite(ratioVal)
            ? `${(ratioVal * 100).toFixed(1)}%${w.is_annualized ? " ann" : ""}`
            : "—";
        const preMvText = fmtPct(w.pre_move_pct);
        const preMvCls = clsBySign(w.pre_move_pct);

        let badgeText = "PENDING";
        let badgeCls = "badge-warn";
        if (w.status === "PASS") {
          badgeText = "PASS";
          badgeCls = "badge-pass";
        } else if (w.status === "REJECT") {
          const primary = (w.rejection_reasons || [])[0] || "REJECT";
          badgeText = primary;
          badgeCls =
            primary === "NOT_ORDER_OR_CATALYST" || primary === "NOT_ORDER_WIN"
              ? "badge-muted"
              : "badge-rej";
        }

        const companyLabel = (w.company_name && w.company_name.trim()) ? w.company_name : (w.symbol || w.scrip_code || "—");
        const catSub = `${w.symbol || w.scrip_code || "—"} · ${w.catalyst_type || "UNPARSED"}`;
        return `
          <div class="wire-row${isSel ? " selected" : ""}" data-scrip="${escapeHtml(w.scrip_code)}" data-news="${escapeHtml(w.news_id)}">
            <div class="wire-time">
              <span>${escapeHtml(w.disseminated_time_ist)}</span>
              <span class="w-date">${escapeHtml(w.disseminated_date_ist)}</span>
            </div>
            <div class="wire-comp">
              <div class="wire-name" title="${escapeHtml(companyLabel)}">${escapeHtml(companyLabel)}</div>
              <div class="wire-sub">${escapeHtml(catSub)}</div>
            </div>
            <div class="wire-val">
              <span>${valText}</span>
              <span class="w-rev">${revText}</span>
            </div>
            <div class="wire-prem ${preMvCls}">${preMvText}</div>
            <div class="wire-status">
              <span class="badge-rect ${badgeCls}" title="${escapeHtml((w.rejection_reasons || []).join(', '))}">${escapeHtml(badgeText)}</span>
            </div>
          </div>
        `;
      })
      .join("");

    // Preserve scroll position smoothly across 3s polling
    listEl.scrollTop = prevScrollTop;
  }

  function renderInspector(data) {
    const wire = data.wire || [];
    const item =
      wire.find((w) => w.news_id === state.selectedNewsId) ||
      wire.find((w) => w.scrip_code === state.selectedScrip);

    if (!item) {
      el("insp-title").textContent = "FILING INSPECTOR";
      el("insp-client").textContent = "—";
      el("insp-timeline").textContent = "—";
      el("insp-ratio").textContent = "—";
      el("insp-reasons").textContent = "—";
      el("insp-summary").textContent = "Select any filing from the wire to inspect parsed details.";
      setLinkState(el("insp-pdf"), null);
      return;
    }

    el("insp-title").textContent = `${item.company_name} (${item.scrip_code})`;
    el("insp-client").textContent = item.client_name || "—";
    el("insp-timeline").textContent = item.execution_timeline_months
      ? `${item.execution_timeline_months} mo`
      : "—";

    const ratioVal = item.annualized_ratio ?? item.order_to_rev_ratio;
    el("insp-ratio").textContent =
      ratioVal !== null && Number.isFinite(ratioVal)
        ? `${(ratioVal * 100).toFixed(1)}%${item.is_annualized ? " ann." : ""}`
        : "—";

    const reasonsEl = el("insp-reasons");
    if (item.status === "PASS") {
      reasonsEl.textContent = "PASS (all gates cleared)";
      reasonsEl.className = "mono insp-val val-up";
    } else if (item.rejection_reasons && item.rejection_reasons.length > 0) {
      reasonsEl.textContent = item.rejection_reasons.join(", ");
      reasonsEl.className = "mono insp-val val-down";
    } else {
      reasonsEl.textContent = item.status;
      reasonsEl.className = "mono insp-val muted-text";
    }

    el("insp-summary").textContent = item.one_line_summary || item.headline || "—";
    setLinkState(el("insp-pdf"), item.pdf_url);
  }

  function selectStock(scrip, newsId = null) {
    const changedScrip = scrip !== state.selectedScrip;
    state.selectedScrip = scrip;
    state.selectedNewsId = newsId;
    if (state.data) {
      renderWire(state.data);
      renderBlotter(state.data);
      renderInspector(state.data);
    }
    if (changedScrip) {
      loadCandles(scrip, true);
    }
  }

  function autoSelectInitial(data) {
    if (state.hasAutoSelected) return;
    const positions = data.positions || [];
    const wire = data.wire || [];

    if (positions.length > 0) {
      state.hasAutoSelected = true;
      selectStock(positions[0].scrip_code, positions[0].news_id);
      return;
    }

    const latestPass = wire.find((w) => w.status === "PASS");
    if (latestPass) {
      state.hasAutoSelected = true;
      selectStock(latestPass.scrip_code, latestPass.news_id);
      return;
    }

    if (wire.length > 0) {
      state.hasAutoSelected = true;
      selectStock(wire[0].scrip_code, wire[0].news_id);
    }
  }

  async function pollState() {
    try {
      const resp = await fetch(`/api/state?mode=${encodeURIComponent(state.mode)}`, {
        credentials: "same-origin",
      });
      if (!resp.ok) return;
      const data = await resp.json();
      state.data = data;

      renderTopBar(data);
      renderNews(data);
      renderBlotter(data);
      renderWire(data);
      renderInspector(data);
      autoSelectInitial(data);

      // Update trade lines smoothly if candles already loaded
      if (state.selectedScrip && state.chartData) {
        applyTradePriceLines(state.selectedScrip);
      }

      // Refresh candles every 30s without resetting zoom/scroll
      if (state.selectedScrip && Date.now() - state.lastCandleFetchMs >= 30000) {
        loadCandles(state.selectedScrip, false);
      }
    } catch (_err) {
      // silent retry on next 3s tick
    }
  }

  function renderNews(data) {
    const items = data.news || [];
    const btn = el("news-toggle");
    const tagEl = el("news-latest-tag");
    const titleEl = el("news-latest-title");
    const drawer = el("news-drawer");
    if (!btn || !titleEl || !drawer) return;

    const expanded = !drawer.classList.contains("hidden");
    btn.textContent = `NEWS (${items.length}) ${expanded ? "▴" : "▾"}`;

    if (items.length === 0) {
      if (tagEl) tagEl.classList.add("hidden");
      titleEl.textContent = "No cached RSS headlines (polls 09:10–15:30 IST).";
      titleEl.className = "news-latest muted-text";
      drawer.innerHTML = "";
      return;
    }

    const first = items[0];
    const firstTag = (first.tags || [])[0] || "";
    if (tagEl) {
      if (firstTag) {
        tagEl.textContent = firstTag;
        tagEl.className =
          firstTag === "MARKET_HOLIDAY"
            ? "badge-rect badge-rej"
            : firstTag === "ORDER_WIN"
              ? "badge-rect badge-pass"
              : "badge-rect badge-warn";
      } else {
        tagEl.classList.add("hidden");
      }
    }
    titleEl.textContent = first.title || "";
    titleEl.className = "news-latest";

    drawer.innerHTML = items
      .map((item) => {
        const tag = (item.tags || [])[0] || "";
        const badgeCls =
          tag === "MARKET_HOLIDAY"
            ? "badge-rej"
            : tag === "ORDER_WIN"
              ? "badge-pass"
              : "badge-warn";
        const badgeHtml = tag
          ? `<span class="badge-rect ${badgeCls}">${escapeHtml(tag)}</span>`
          : "";
        const safeTitle = escapeHtml(item.title || "");
        const linkHtml = item.link
          ? `<a href="${escapeHtml(item.link)}" target="_blank" rel="noopener noreferrer" title="${safeTitle}">${safeTitle}</a>`
          : `<span>${safeTitle}</span>`;
        return `
          <div class="news-item">
            ${badgeHtml}
            ${linkHtml}
            <span class="news-src">${escapeHtml(item.source || "")}</span>
          </div>
        `;
      })
      .join("");
  }

  // --- Event Binding ---
  function bindEvents() {
    // News drawer toggle
    const newsBtn = el("news-toggle");
    if (newsBtn) {
      newsBtn.addEventListener("click", () => {
        const drawer = el("news-drawer");
        if (!drawer) return;
        drawer.classList.toggle("hidden");
        if (state.data) renderNews(state.data);
      });
    }

    // PnL window toggle (24H | 7D | 30D | LIFE)
    document.querySelectorAll(".seg-btn[data-pnl]").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".seg-btn[data-pnl]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.pnlWindow = btn.dataset.pnl;
        if (state.data) renderTopBar(state.data);
      });
    });

    // Mode toggle (ALL | LIVE | REPLAY)
    document.querySelectorAll(".seg-btn[data-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".seg-btn[data-mode]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.mode = btn.dataset.mode;
        pollState();
      });
    });

    // Timeframe tabs (1m | 5m | 15m)
    document.querySelectorAll(".tf-btn[data-tf]").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tf-btn[data-tf]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.interval = btn.dataset.tf;
        if (state.selectedScrip) {
          loadCandles(state.selectedScrip, true);
        }
      });
    });

    // Blotter tabs
    document.querySelectorAll(".tab-btn[data-btab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tab-btn[data-btab]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.blotterTab = btn.dataset.btab;
        if (state.data) renderBlotter(state.data);
      });
    });

    // Wire filter tabs
    document.querySelectorAll(".tab-btn[data-wfilter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tab-btn[data-wfilter]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.wireFilter = btn.dataset.wfilter;
        if (state.data) renderWire(state.data);
      });
    });

    // Wire search input
    el("wire-search").addEventListener("input", (e) => {
      state.wireSearch = e.target.value || "";
      if (state.data) renderWire(state.data);
    });

    // Delegated click: wire row
    el("wire-list").addEventListener("click", (e) => {
      const row = e.target.closest(".wire-row");
      if (!row) return;
      selectStock(row.dataset.scrip, row.dataset.news);
    });

    // Delegated click: blotter row
    el("blotter-tbody").addEventListener("click", (e) => {
      const row = e.target.closest("tr.clickable");
      if (!row) return;
      selectStock(row.dataset.scrip, row.dataset.news);
    });
  }

  // --- Boot ---
  document.addEventListener("DOMContentLoaded", () => {
    initChart();
    bindEvents();
    pollState();
    setInterval(pollState, 3000);
  });
})();

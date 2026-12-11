(() => {
  "use strict";

  // === Client Application State ===
  // Holds active chart settings, live quote cache, broker state, and WS handle.
  const state = {
    symbol: "NVDA",
    timeframe: "5m",
    range: "1D",
    amountMode: "SHARES",
    lastPrice: null,
    candles: [],
    openOrders: [],
    positions: [],
    priceLines: [],
    ws: null,
    limitManuallyEdited: false,
  };

  // === DOM Element References ===
  const el = {
    symbolSearchForm: document.getElementById("symbol-search-form"),
    symbolSearchInput: document.getElementById("symbol-search-input"),
    dbStatsPill: document.getElementById("db-stats-pill"),
    accountMetrics: document.getElementById("account-metrics"),
    ibStatusPill: document.getElementById("ib-status-pill"),
    ibConnectBtn: document.getElementById("ib-connect-btn"),
    screenerTbody: document.getElementById("screener-tbody"),
    refreshScreenerBtn: document.getElementById("refresh-screener-btn"),
    syncHistoryBtn: document.getElementById("sync-history-btn"),
    syncProgressWrap: document.getElementById("sync-progress-wrap"),
    syncProgressLabel: document.getElementById("sync-progress-label"),
    syncProgressPct: document.getElementById("sync-progress-pct"),
    syncProgressFill: document.getElementById("sync-progress-fill"),
    chartSymbol: document.getElementById("chart-symbol"),
    chartPrice: document.getElementById("chart-price"),
    chartChange: document.getElementById("chart-change"),
    chartSourceBadge: document.getElementById("chart-source-badge"),
    chartNoteBanner: document.getElementById("chart-note-banner"),
    chartContainer: document.getElementById("chart-container"),
    timeframeButtons: document.getElementById("timeframe-buttons"),
    rangeButtons: document.getElementById("range-buttons"),
    ticketSymbolBadge: document.getElementById("ticket-symbol-badge"),
    limitPriceInput: document.getElementById("limit-price-input"),
    useLastBtn: document.getElementById("use-last-btn"),
    amountInput: document.getElementById("amount-input"),
    amountModeToggle: document.getElementById("amount-mode-toggle"),
    orderEstimate: document.getElementById("order-estimate"),
    tifSelect: document.getElementById("tif-select"),
    outsideRthChk: document.getElementById("outside-rth-chk"),
    overnightChk: document.getElementById("overnight-chk"),
    overnightHint: document.getElementById("overnight-hint"),
    buyBtn: document.getElementById("buy-btn"),
    sellBtn: document.getElementById("sell-btn"),
    toastArea: document.getElementById("toast-area"),
    bottomTabs: document.getElementById("bottom-tabs"),
    refreshOrdersBtn: document.getElementById("refresh-orders-btn"),
    openOrdersTbody: document.getElementById("open-orders-tbody"),
    positionsTbody: document.getElementById("positions-tbody"),
    orderHistoryTbody: document.getElementById("order-history-tbody"),
  };

  // === TradingView Lightweight Charts (v4.2.3) Setup ===
  // Create dark-themed chart canvas with candlestick + bottom-anchored volume series.
  const chart = LightweightCharts.createChart(el.chartContainer, {
    width: el.chartContainer.clientWidth,
    height: el.chartContainer.clientHeight,
    layout: {
      background: { type: "solid", color: "#131924" },
      textColor: "#cbd5e1",
    },
    grid: {
      vertLines: { color: "#1d2636" },
      horzLines: { color: "#1d2636" },
    },
    crosshair: {
      mode: LightweightCharts.CrosshairMode.Normal,
    },
    rightPriceScale: {
      borderColor: "#253046",
    },
    timeScale: {
      borderColor: "#253046",
      timeVisible: true,
      secondsVisible: false,
    },
  });

  const candleSeries = chart.addCandlestickSeries({
    upColor: "#22c55e",
    downColor: "#ef4444",
    borderVisible: false,
    wickUpColor: "#22c55e",
    wickDownColor: "#ef4444",
  });

  const volumeSeries = chart.addHistogramSeries({
    priceFormat: { type: "volume" },
    priceScaleId: "",
  });

  // Reserve bottom 20% of the chart pane for volume bars.
  volumeSeries.priceScale().applyOptions({
    scaleMargins: { top: 0.8, bottom: 0 },
  });

  // Keep chart canvas sized cleanly whenever the browser window or grid resizes.
  const resizeObserver = new ResizeObserver((entries) => {
    for (const entry of entries) {
      const { width, height } = entry.contentRect;
      if (width > 0 && height > 0) {
        chart.resize(Math.floor(width), Math.floor(height));
      }
    }
  });
  resizeObserver.observe(el.chartContainer);

  // Clicking on the chart copies the Y-axis price directly into the Limit Price input.
  chart.subscribeClick((param) => {
    if (!param || !param.point) return;
    const clickedPrice = candleSeries.coordinateToPrice(param.point.y);
    if (clickedPrice !== null && Number.isFinite(clickedPrice) && clickedPrice > 0) {
      el.limitPriceInput.value = clickedPrice.toFixed(2);
      state.limitManuallyEdited = true;
      updateOrderEstimate();
    }
  });

  // === Formatting & Notification Helpers ===
  function fmtMarketCap(val) {
    if (val === null || val === undefined) return "--";
    if (val >= 1e12) return `$${(val / 1e12).toFixed(2)}T`;
    if (val >= 1e9) return `$${(val / 1e9).toFixed(1)}B`;
    if (val >= 1e6) return `$${(val / 1e6).toFixed(1)}M`;
    return `$${val.toLocaleString()}`;
  }

  function fmtPrice(val) {
    if (val === null || val === undefined || !Number.isFinite(Number(val))) return "--";
    return `$${Number(val).toFixed(2)}`;
  }

  function fmtTime(epochSec) {
    return new Date(epochSec * 1000).toLocaleString();
  }

  function showToast(message, kind = "info") {
    const div = document.createElement("div");
    div.className = `toast toast-${kind}`;
    div.textContent = message;
    el.toastArea.prepend(div);
    while (el.toastArea.children.length > 4) {
      el.toastArea.lastChild.remove();
    }
    setTimeout(() => {
      if (div.parentNode) div.remove();
    }, 6500);
  }

  // === REST API Fetch Wrapper ===
  async function apiFetch(url, options = {}) {
    const resp = await fetch(url, options);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.detail || `Request failed (${resp.status})`);
    }
    return data;
  }

  // === IB Gateway Status & Health Rendering ===
  function renderIBStatus(status) {
    if (!status) return;
    if (status.connected) {
      const acct = status.account || "Unknown";
      if (status.paper_verified) {
        el.ibStatusPill.className = "pill pill-connected";
        el.ibStatusPill.textContent = `Connected • ${acct} • Port ${status.port}`;
      } else {
        el.ibStatusPill.className = "pill pill-warning";
        el.ibStatusPill.textContent = `Non-Paper Guard • ${acct} • Port ${status.port}`;
      }
      el.ibConnectBtn.textContent = "Reconnect IB";
    } else {
      el.ibStatusPill.className = "pill pill-disconnected";
      el.ibStatusPill.textContent = `Disconnected (${status.host}:${status.port})`;
      el.ibConnectBtn.textContent = "Connect IB";
    }

    const ccy = status.account_currency ? `${status.account_currency} ` : "$";
    const netLiq = status.net_liquidation != null ? `${ccy}${Number(status.net_liquidation).toLocaleString(undefined, { maximumFractionDigits: 0 })}` : "--";
    const bp = status.buying_power != null ? `${ccy}${Number(status.buying_power).toLocaleString(undefined, { maximumFractionDigits: 0 })}` : "--";
    el.accountMetrics.textContent = `NetLiq: ${netLiq} | BP: ${bp}`;
  }

  async function refreshHealth() {
    try {
      const data = await apiFetch("/api/health");
      renderIBStatus(data.ibkr);
      const total = data.db?.total_candles ?? 0;
      const syms = data.db?.distinct_symbols ?? 0;
      el.dbStatsPill.textContent = `SQLite: ${total.toLocaleString()} bars (${syms} syms)`;
    } catch (err) {
      console.error("Health check failed:", err);
    }
  }

  // === Market Cap Screener ===
  async function loadScreener(refresh = false) {
    try {
      el.refreshScreenerBtn.disabled = true;
      const items = await apiFetch(`/api/screener?refresh=${refresh}&limit=30`);
      renderScreener(items);
    } catch (err) {
      showToast(`Screener error: ${err.message}`, "error");
    } finally {
      el.refreshScreenerBtn.disabled = false;
    }
  }

  function renderScreener(items) {
    if (!items || items.length === 0) {
      el.screenerTbody.innerHTML = '<tr><td colspan="4" class="empty-cell">No screened stocks</td></tr>';
      return;
    }
    el.screenerTbody.innerHTML = "";
    for (const item of items) {
      const tr = document.createElement("tr");
      if (item.symbol === state.symbol) tr.classList.add("active-row");
      const chg = item.change_pct;
      const chgClass = chg == null ? "" : chg >= 0 ? "pos" : "neg";
      const chgText = chg == null ? "--" : `${chg >= 0 ? "+" : ""}${chg.toFixed(2)}%`;

      tr.innerHTML = `
        <td><strong>${item.symbol}</strong></td>
        <td class="num">${fmtMarketCap(item.market_cap)}</td>
        <td class="num">${fmtPrice(item.price)}</td>
        <td class="num ${chgClass}">${chgText}</td>
      `;
      tr.addEventListener("click", () => selectSymbol(item.symbol));
      el.screenerTbody.appendChild(tr);
    }
  }

  // === Chart Data Loading, Live Candle Bucketing & Price Lines ===
  // Mirrors backend bucket_timestamp() so live WebSocket ticks update the exact candle bar.
  function bucketTimestamp(ts, timeframe) {
    if (timeframe === "5m") return Math.floor(ts / 300) * 300;
    if (timeframe === "1h") return Math.floor(ts / 3600) * 3600;
    if (timeframe === "1D") return Math.floor(ts / 86400) * 86400;
    const weekSecs = 7 * 86400;
    const offset = 3 * 86400;
    return Math.floor((ts + offset) / weekSecs) * weekSecs - offset;
  }

  async function selectSymbol(symbol) {
    const cleaned = symbol.trim().toUpperCase();
    if (!cleaned) return;
    state.symbol = cleaned;
    state.limitManuallyEdited = false;

    el.chartSymbol.textContent = cleaned;
    el.ticketSymbolBadge.textContent = cleaned;
    el.symbolSearchInput.value = cleaned;

    // Highlight matching row in the screener table.
    for (const row of el.screenerTbody.querySelectorAll("tr")) {
      const firstCell = row.querySelector("td strong");
      row.classList.toggle("active-row", firstCell && firstCell.textContent === cleaned);
    }

    sendWSSubscribe();
    await loadCandles();
    refreshPriceLines();
    refreshHealth();
  }

  async function loadCandles() {
    try {
      const url = `/api/candles/${encodeURIComponent(state.symbol)}?timeframe=${state.timeframe}&range=${state.range}&refresh=true`;
      const data = await apiFetch(url);
      state.candles = data.candles || [];

      candleSeries.setData(
        state.candles.map((c) => ({
          time: c.time,
          open: c.open,
          high: c.high,
          low: c.low,
          close: c.close,
        }))
      );
      volumeSeries.setData(
        state.candles.map((c) => ({
          time: c.time,
          value: c.volume,
          color: c.close >= c.open ? "rgba(34, 197, 94, 0.35)" : "rgba(239, 68, 68, 0.35)",
        }))
      );
      chart.timeScale().fitContent();

      el.chartSourceBadge.textContent = `${data.source} (${data.stored_count} stored)`;
      if (data.note) {
        el.chartNoteBanner.textContent = data.note;
        el.chartNoteBanner.classList.remove("hidden");
      } else {
        el.chartNoteBanner.classList.add("hidden");
      }

      if (state.candles.length > 0) {
        const last = state.candles[state.candles.length - 1];
        updateDisplayedPrice(last.close, null);
      }

      // Fetch latest quote in parallel for daily % change display.
      apiFetch(`/api/quote/${encodeURIComponent(state.symbol)}`)
        .then((q) => updateDisplayedPrice(q.price, q.change_pct))
        .catch(() => {});
    } catch (err) {
      showToast(`Chart load failed: ${err.message}`, "error");
    }
  }

  function updateDisplayedPrice(price, changePct) {
    if (price == null || !Number.isFinite(Number(price))) return;
    const p = Number(price);
    state.lastPrice = p;
    el.chartPrice.textContent = `$${p.toFixed(2)}`;

    if (changePct != null && Number.isFinite(Number(changePct))) {
      const c = Number(changePct);
      el.chartChange.textContent = `${c >= 0 ? "+" : ""}${c.toFixed(2)}%`;
      el.chartChange.className = `chart-change ${c >= 0 ? "pos" : "neg"}`;
    } else {
      el.chartChange.textContent = "";
    }

    // Auto-fill Limit Price until the user manually types or clicks a price on the chart.
    if (!state.limitManuallyEdited || !el.limitPriceInput.value) {
      el.limitPriceInput.value = p.toFixed(2);
      updateOrderEstimate();
    }
  }

  function applyLiveQuote(quote) {
    if (!quote || quote.symbol !== state.symbol) return;
    updateDisplayedPrice(quote.price, quote.change_pct);

    if (!state.candles.length) return;
    const lastBar = state.candles[state.candles.length - 1];
    const bucketTs = bucketTimestamp(quote.timestamp, state.timeframe);

    let updatedBar;
    if (bucketTs <= lastBar.time) {
      updatedBar = {
        time: lastBar.time,
        open: lastBar.open,
        high: Math.max(lastBar.high, quote.price),
        low: Math.min(lastBar.low, quote.price),
        close: quote.price,
        volume: lastBar.volume,
      };
      state.candles[state.candles.length - 1] = updatedBar;
    } else {
      updatedBar = {
        time: bucketTs,
        open: quote.price,
        high: quote.price,
        low: quote.price,
        close: quote.price,
        volume: 0,
      };
      state.candles.push(updatedBar);
    }

    candleSeries.update({
      time: updatedBar.time,
      open: updatedBar.open,
      high: updatedBar.high,
      low: updatedBar.low,
      close: updatedBar.close,
    });
  }

  // Draw horizontal dashed/dotted overlays for active IBKR limit orders and open positions.
  function refreshPriceLines() {
    for (const line of state.priceLines) {
      try {
        candleSeries.removePriceLine(line);
      } catch (_) {}
    }
    state.priceLines = [];

    for (const ord of state.openOrders) {
      if (ord.symbol !== state.symbol) continue;
      const isBuy = ord.action === "BUY";
      const line = candleSeries.createPriceLine({
        price: ord.limit_price,
        color: isBuy ? "#22c55e" : "#ef4444",
        lineWidth: 1,
        lineStyle: LightweightCharts.LineStyle.Dashed,
        axisLabelVisible: true,
        title: `${ord.action} ${ord.quantity} @ ${ord.limit_price.toFixed(2)}`,
      });
      state.priceLines.push(line);
    }

    for (const pos of state.positions) {
      if (pos.symbol !== state.symbol || !pos.avg_cost) continue;
      const line = candleSeries.createPriceLine({
        price: pos.avg_cost,
        color: "#3b82f6",
        lineWidth: 1,
        lineStyle: LightweightCharts.LineStyle.Dotted,
        axisLabelVisible: true,
        title: `POS ${pos.quantity} @ ${pos.avg_cost.toFixed(2)}`,
      });
      state.priceLines.push(line);
    }
  }

  // === Order Ticket Preview, Submission & Cancellation ===
  function updateOrderEstimate() {
    const price = parseFloat(el.limitPriceInput.value);
    const amt = parseFloat(el.amountInput.value);
    if (!Number.isFinite(price) || price <= 0 || !Number.isFinite(amt) || amt <= 0) {
      el.orderEstimate.textContent = "Est: -- shares • $--";
      return;
    }
    if (state.amountMode === "SHARES") {
      const shares = Math.floor(amt);
      const notional = shares * price;
      el.orderEstimate.textContent = `Est: ${shares} shares • $${notional.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
    } else {
      const shares = Math.floor(amt / price);
      const notional = shares * price;
      el.orderEstimate.textContent = `Est: ${shares} shares • $${notional.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
    }
  }

  async function submitOrder(action) {
    const limitPrice = parseFloat(el.limitPriceInput.value);
    const amount = parseFloat(el.amountInput.value);
    if (!Number.isFinite(limitPrice) || limitPrice <= 0) {
      showToast("Enter a valid positive Limit Price.", "error");
      return;
    }
    if (!Number.isFinite(amount) || amount <= 0) {
      showToast("Enter a valid positive Amount.", "error");
      return;
    }

    const payload = {
      symbol: state.symbol,
      action,
      limit_price: limitPrice,
      amount,
      amount_mode: state.amountMode,
      tif: el.tifSelect.value,
      outside_rth: el.outsideRthChk.checked,
      overnight: el.overnightChk.checked,
    };

    try {
      el.buyBtn.disabled = true;
      el.sellBtn.disabled = true;
      const rec = await apiFetch("/api/orders", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const extra = rec.message ? ` (${rec.message})` : "";
      showToast(
        `${rec.action} ${rec.quantity} ${rec.symbol} @ $${rec.limit_price.toFixed(2)} [${rec.exchange}/${rec.tif}] -> ${rec.status}${extra}`,
        "success"
      );
      await refreshBrokerTables();
    } catch (err) {
      showToast(`Order rejected: ${err.message}`, "error");
    } finally {
      el.buyBtn.disabled = false;
      el.sellBtn.disabled = false;
    }
  }

  async function cancelOrder(ibOrderId) {
    try {
      await apiFetch(`/api/orders/${ibOrderId}`, { method: "DELETE" });
      showToast(`Cancel requested for IB order #${ibOrderId}`, "info");
      await refreshBrokerTables();
    } catch (err) {
      showToast(`Cancel failed: ${err.message}`, "error");
    }
  }

  // === Bottom Panel Broker Tables (Open Orders / Positions / SQLite History) ===
  async function refreshBrokerTables() {
    try {
      const [openOrders, positions, history] = await Promise.all([
        apiFetch("/api/orders/open"),
        apiFetch("/api/positions"),
        apiFetch("/api/orders/history"),
      ]);
      state.openOrders = openOrders;
      state.positions = positions;
      renderOpenOrders(openOrders);
      renderPositions(positions);
      renderOrderHistory(history);
      refreshPriceLines();
    } catch (err) {
      console.error("Failed refreshing broker tables:", err);
    }
  }

  function renderOpenOrders(orders) {
    if (!orders || orders.length === 0) {
      el.openOrdersTbody.innerHTML = '<tr><td colspan="10" class="empty-cell">No open orders</td></tr>';
      return;
    }
    el.openOrdersTbody.innerHTML = "";
    for (const o of orders) {
      const tr = document.createElement("tr");
      const flags = `${o.outside_rth ? "RTH+" : "RTH"} / ${o.overnight ? "OVN" : "-"}`;
      tr.innerHTML = `
        <td>${o.ib_order_id ?? "--"}</td>
        <td><strong>${o.symbol}</strong></td>
        <td class="${o.action === "BUY" ? "pos" : "neg"}">${o.action}</td>
        <td class="num">${o.quantity}</td>
        <td class="num">$${o.limit_price.toFixed(2)}</td>
        <td>${o.tif}</td>
        <td>${flags}</td>
        <td>${o.exchange}</td>
        <td>${o.status}</td>
        <td class="num"><button class="btn btn-secondary btn-xs cancel-btn">Cancel</button></td>
      `;
      tr.querySelector(".cancel-btn").addEventListener("click", () => cancelOrder(o.ib_order_id));
      el.openOrdersTbody.appendChild(tr);
    }
  }

  function renderPositions(positions) {
    if (!positions || positions.length === 0) {
      el.positionsTbody.innerHTML = '<tr><td colspan="4" class="empty-cell">No open positions</td></tr>';
      return;
    }
    el.positionsTbody.innerHTML = "";
    for (const p of positions) {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${p.account}</td>
        <td><strong>${p.symbol}</strong></td>
        <td class="num ${p.quantity >= 0 ? "pos" : "neg"}">${p.quantity}</td>
        <td class="num">$${p.avg_cost.toFixed(2)}</td>
      `;
      el.positionsTbody.appendChild(tr);
    }
  }

  function renderOrderHistory(history) {
    if (!history || history.length === 0) {
      el.orderHistoryTbody.innerHTML = '<tr><td colspan="12" class="empty-cell">No order history</td></tr>';
      return;
    }
    el.orderHistoryTbody.innerHTML = "";
    for (const o of history) {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${fmtTime(o.created_at)}</td>
        <td>${o.ib_order_id ?? "--"}</td>
        <td><strong>${o.symbol}</strong></td>
        <td class="${o.action === "BUY" ? "pos" : "neg"}">${o.action}</td>
        <td class="num">${o.quantity}</td>
        <td class="num">$${o.limit_price.toFixed(2)}</td>
        <td>${o.tif}</td>
        <td>${o.outside_rth ? "Yes" : "No"}</td>
        <td>${o.overnight ? "Yes" : "No"}</td>
        <td>${o.exchange}</td>
        <td>${o.status}</td>
        <td>${o.message || ""}</td>
      `;
      el.orderHistoryTbody.appendChild(tr);
    }
  }

  // === WebSocket Connection & Real-Time Event Routing ===
  function connectWS() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws`);
    state.ws = ws;

    ws.onopen = () => {
      sendWSSubscribe();
    };

    ws.onmessage = (event) => {
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch {
        return;
      }

      if (msg.type === "ib_status") {
        renderIBStatus(msg.data);
      } else if (msg.type === "quote") {
        applyLiveQuote(msg.data);
      } else if (msg.type === "order_update") {
        refreshBrokerTables();
        refreshHealth();
      } else if (msg.type === "sync_progress") {
        const done = msg.done || 0;
        const total = msg.total || 1;
        const pct = Math.min(100, Math.round((done / total) * 100));
        el.syncProgressWrap.classList.remove("hidden");
        el.syncProgressLabel.textContent = msg.finished
          ? `Synced ${done} datasets into SQLite`
          : `Syncing ${msg.symbol || ""} (${msg.timeframe || ""})...`;
        el.syncProgressPct.textContent = `${pct}%`;
        el.syncProgressFill.style.width = `${pct}%`;
        if (msg.finished) {
          refreshHealth();
          setTimeout(() => el.syncProgressWrap.classList.add("hidden"), 3500);
        }
      }
    };

    // Auto-reconnect after 3s if the backend restarts or socket drops.
    ws.onclose = () => {
      setTimeout(connectWS, 3000);
    };
  }

  function sendWSSubscribe() {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(
        JSON.stringify({
          action: "subscribe",
          symbol: state.symbol,
          timeframe: state.timeframe,
        })
      );
    }
  }

  // === UI Event Bindings ===
  el.symbolSearchForm.addEventListener("submit", (e) => {
    e.preventDefault();
    selectSymbol(el.symbolSearchInput.value);
  });

  el.ibConnectBtn.addEventListener("click", async () => {
    try {
      el.ibConnectBtn.disabled = true;
      const status = await apiFetch("/api/ibkr/connect", { method: "POST" });
      renderIBStatus(status);
      if (status.connected) {
        showToast(`Connected to IB Gateway (${status.account})`, "success");
        await refreshBrokerTables();
      } else {
        showToast(status.error || "Could not connect to IB Gateway on 127.0.0.1:4002", "error");
      }
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      el.ibConnectBtn.disabled = false;
    }
  });

  el.refreshScreenerBtn.addEventListener("click", () => loadScreener(true));

  el.syncHistoryBtn.addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/screener/sync-history", { method: "POST" });
      if (res.started) {
        showToast(`Background SQLite history sync started for ${res.symbols} stocks.`, "info");
      } else {
        showToast("History sync is already running.", "info");
      }
    } catch (err) {
      showToast(`Sync failed: ${err.message}`, "error");
    }
  });

  el.timeframeButtons.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-tf]");
    if (!btn) return;
    state.timeframe = btn.dataset.tf;
    for (const b of el.timeframeButtons.querySelectorAll(".seg-btn")) {
      b.classList.toggle("active", b === btn);
    }
    sendWSSubscribe();
    loadCandles();
  });

  el.rangeButtons.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-range]");
    if (!btn) return;
    state.range = btn.dataset.range;
    for (const b of el.rangeButtons.querySelectorAll(".seg-btn")) {
      b.classList.toggle("active", b === btn);
    }
    loadCandles();
  });

  el.amountModeToggle.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-mode]");
    if (!btn) return;
    state.amountMode = btn.dataset.mode;
    for (const b of el.amountModeToggle.querySelectorAll(".seg-btn")) {
      b.classList.toggle("active", b === btn);
    }
    el.amountInput.step = state.amountMode === "SHARES" ? "1" : "10";
    updateOrderEstimate();
  });

  el.limitPriceInput.addEventListener("input", () => {
    state.limitManuallyEdited = true;
    updateOrderEstimate();
  });
  el.amountInput.addEventListener("input", updateOrderEstimate);

  el.useLastBtn.addEventListener("click", () => {
    if (state.lastPrice != null) {
      el.limitPriceInput.value = state.lastPrice.toFixed(2);
      state.limitManuallyEdited = false;
      updateOrderEstimate();
    }
  });

  el.overnightChk.addEventListener("change", () => {
    el.overnightHint.classList.toggle("hidden", !el.overnightChk.checked);
  });

  el.buyBtn.addEventListener("click", () => submitOrder("BUY"));
  el.sellBtn.addEventListener("click", () => submitOrder("SELL"));

  el.bottomTabs.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-tab]");
    if (!btn) return;
    const target = btn.dataset.tab;
    for (const b of el.bottomTabs.querySelectorAll(".tab-btn")) {
      b.classList.toggle("active", b === btn);
    }
    for (const pane of document.querySelectorAll(".tab-pane")) {
      pane.classList.toggle("active", pane.id === `tab-${target}`);
    }
  });

  el.refreshOrdersBtn.addEventListener("click", () => {
    refreshHealth();
    refreshBrokerTables();
  });

  // === Initial Application Boot Sequence ===
  async function init() {
    connectWS();
    await refreshHealth();
    await loadScreener(true);
    await selectSymbol(state.symbol);
    await refreshBrokerTables();
  }

  init();
})();

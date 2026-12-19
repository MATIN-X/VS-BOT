(() => {
  const $ = (selector, root = document) => root.querySelector(selector);
  const el = (tag, className, text) => { const node = document.createElement(tag); if (className) node.className = className; if (text !== undefined) node.textContent = text; return node; };
  const statusNames = {awaiting_payment: "در انتظار پرداخت", pending_review: "در انتظار بررسی مالی", paid: "تأیید و تحویل‌شده", rejected: "ردشده", cancelled: "لغوشده", expired: "منقضی‌شده"};
  const money = n => `${Number(n || 0).toLocaleString('fa-IR')} تومان`;
  let config = {};
  let currentUser = null;
  const referralStorageKey = 'vpnshop_referral_code';
  function referralForAuth() {
    let code = new URLSearchParams(location.search).get('ref') || '';
    if (code.toLowerCase().startsWith('ref_')) code = code.slice(4);
    if (/^[A-Za-z0-9]{10}$/.test(code)) sessionStorage.setItem(referralStorageKey, code.toUpperCase());
    else code = sessionStorage.getItem(referralStorageKey) || '';
    if (!/^[A-Za-z0-9]{10}$/.test(code)) { sessionStorage.removeItem(referralStorageKey); code = ''; }
    return code ? {referral_code: code.toUpperCase()} : {};
  }
  function clearReferralAfterAuth() {
    sessionStorage.removeItem(referralStorageKey);
    const url = new URL(location.href);
    if (url.searchParams.has('ref')) { url.searchParams.delete('ref'); history.replaceState(null, '', url); }
  }

  function showMessage(text, isError = false) {
    const box = $('#message'); box.textContent = text; box.classList.toggle('error', isError); box.hidden = false;
    window.setTimeout(() => { box.hidden = true; }, 8000);
  }
  function csrf() {
    const entry = document.cookie.split('; ').find(x => x.startsWith(`${config.csrf_cookie || 'vpnshop_csrf'}=`));
    return entry ? decodeURIComponent(entry.split('=').slice(1).join('=')) : '';
  }
  async function api(path, options = {}) {
    const headers = new Headers(options.headers || {});
    if (options.body && !(options.body instanceof FormData)) headers.set('Content-Type', 'application/json');
    if (options.method && options.method !== 'GET' && options.method !== 'HEAD') headers.set('X-CSRF-Token', csrf());
    const response = await fetch(path, {...options, headers, credentials: 'same-origin', cache: 'no-store'});
    if (response.status === 401) throw new Error('ورود منقضی شده است؛ دوباره با تلگرام وارد شوید.');
    if (!response.ok) {
      const body = await response.text();
      throw new Error(body.slice(0, 500) || 'درخواست انجام نشد.');
    }
    return response.json();
  }
  function setBusy(busy) { $('#veil').hidden = !busy; }
  function pickTab(name) {
    document.querySelectorAll('.tab').forEach(button => button.classList.toggle('active', button.dataset.tab === name));
    document.querySelectorAll('.pane').forEach(pane => pane.hidden = pane.id !== `pane-${name}`);
    if (name === 'orders') loadOrders();
    if (name === 'services') loadServices();
    if (name === 'reseller') loadReseller();
    if (name === 'admin') loadAdmin();
  }
  function loginWidget() {
    const slot = $('#login-widget'); slot.replaceChildren();
    if (!config.telegram_bot_username) { $('#login-status').textContent = 'ورود وب هنوز تنظیم نشده است. می‌توانید مینی‌اپ را از منوی ربات باز کنید.'; return; }
    const script = document.createElement('script');
    script.src = 'https://telegram.org/js/telegram-widget.js?22';
    script.async = true;
    script.dataset.telegramLogin = config.telegram_bot_username;
    script.dataset.size = 'large';
    script.dataset.userpic = 'false';
    script.dataset.requestAccess = 'write';
    script.dataset.onauth = 'onTelegramAuth(user)';
    slot.append(script);
  }
  window.onTelegramAuth = async user => {
    try { setBusy(true); await api('/api/auth/login', {method: 'POST', body: JSON.stringify({...user, ...referralForAuth()})}); clearReferralAfterAuth(); await boot(); }
    catch (error) { $('#login-status').textContent = error.message; }
    finally { setBusy(false); }
  };
  async function authenticateMiniApp() {
    const webApp = window.Telegram && window.Telegram.WebApp;
    if (!webApp || !webApp.initData) return false;
    webApp.ready(); webApp.expand();
    try { await api('/api/auth/miniapp', {method: 'POST', body: JSON.stringify({init_data: webApp.initData, ...referralForAuth()})}); clearReferralAfterAuth(); return true; }
    catch (error) { $('#login-status').textContent = error.message; return false; }
  }
  async function boot() {
    try {
      currentUser = await api('/api/me');
      const referral = referralForAuth();
      if (referral.referral_code) {
        try { await api('/api/resellers/referral', {method: 'POST', body: JSON.stringify(referral)}); clearReferralAfterAuth(); }
        catch { /* Keep the referral until the next authenticated page load. */ }
      }
      $('#welcome').hidden = true; $('#dashboard').hidden = false; $('#identity').textContent = `شناسه تلگرام: ${Number(currentUser.user_id).toLocaleString('fa-IR')}`;
      $('#welcome-title').textContent = currentUser.phone_verified ? 'خوش آمدید' : 'پیش از خرید شماره‌تان را تأیید کنید';
      if (currentUser.channel_required && !currentUser.channel_member) {
        const notice = $('#channel-notice'); notice.replaceChildren(document.createTextNode('برای استفاده از فروشگاه ابتدا در کانال عضو شوید. ')); notice.hidden = false;
        if (currentUser.channel_url) { const link = el('a', '', 'ورود به کانال'); link.href = currentUser.channel_url; link.target = '_blank'; link.rel = 'noopener noreferrer'; notice.append(link, document.createTextNode(' · ')); }
        const retry = el('button', 'button ghost', 'بررسی دوباره'); retry.onclick = () => location.reload(); notice.append(retry);
        $('#pane-shop').hidden = true; document.querySelectorAll('.tab').forEach(button => button.hidden = true); return;
      }
      $('#admin-tab').hidden = !currentUser.is_finance;
      document.querySelectorAll('.tab[data-tab]').forEach(button => button.addEventListener('click', () => pickTab(button.dataset.tab)));
      $('#logout').onclick = async () => { try { await api('/api/logout', {method: 'POST', body: '{}'}); location.reload(); } catch (e) { showMessage(e.message, true); } };
      await loadPlans();
      if (window.location.pathname === '/admin' && currentUser.is_finance) pickTab('admin');
    } catch (error) {
      $('#dashboard').hidden = true; $('#welcome').hidden = false; $('#identity').textContent = 'ورود امن با تلگرام';
      if (error.message !== 'ورود منقضی شده است؛ دوباره با تلگرام وارد شوید.') $('#login-status').textContent = error.message;
      loginWidget();
    }
  }
  function priceFor(plan, gb) {
    const tiers = plan.pricing_tiers || [];
    let rate = null;
    for (const tier of tiers) if (gb >= tier.min_gb) rate = tier.rate_toman;
    return rate ? {rate, total: rate * gb} : null;
  }
  async function loadPlans() {
    const {plans} = await api('/api/plans'); const root = $('#plans'); root.replaceChildren();
    if (!plans.length) { root.append(el('div', 'empty', 'در حال حاضر پلنی برای فروش فعال نیست.')); return; }
    for (const plan of plans) {
      const card = el('article', 'plan-card');
      card.append(el('h3', '', plan.name), el('p', '', plan.description || 'سرویس اتصال خصوصی'));
      const price = el('div', 'price', plan.pricing_mode === 'per_gb' ? 'قیمت بر اساس حجم' : money(plan.price_toman)); card.append(price);
      const meta = el('div', 'plan-meta');
      meta.append(el('span', 'pill', `${Number(plan.duration_days).toLocaleString('fa-IR')} روز`));
      if (plan.data_limit_gb) meta.append(el('span', 'pill', `${Number(plan.data_limit_gb).toLocaleString('fa-IR')} GB`));
      card.append(meta);
      let volume;
      if (plan.pricing_mode === 'per_gb') {
        volume = el('input', 'volume-input'); volume.type = 'number'; volume.min = '1'; volume.max = '1000000'; volume.placeholder = 'حجم به GB'; volume.inputMode = 'numeric';
        volume.addEventListener('input', () => { const p = priceFor(plan, Number(volume.value)); price.textContent = p ? `${money(p.total)} · ${money(p.rate)}/GB` : 'حجم را وارد کنید'; });
        card.append(volume);
      }
      const button = el('button', 'button', 'ثبت سفارش'); button.type = 'button';
      if (!config.manual_enabled && !config.bale_enabled) { button.disabled = true; button.textContent = 'پرداخت تنظیم نشده است'; }
      button.onclick = async () => {
        const gb = volume ? Number(volume.value) : null;
        if (volume && (!Number.isInteger(gb) || gb < 1 || gb > 1000000)) { showMessage('حجم معتبر وارد کنید.', true); return; }
        const quote = volume ? priceFor(plan, gb) : null;
        if (volume && !quote) { showMessage('نرخ فعلی برای این حجم پیدا نشد. صفحه را تازه‌سازی کنید.', true); return; }
        button.disabled = true;
        try {
          const result = await api('/api/orders', {method: 'POST', body: JSON.stringify({plan_id: plan.id, requested_gb: gb, expected_volume_rate_toman: quote ? Number(quote.rate) : null, coupon_code: $('#coupon').value.trim() || null, payment_method: $('#payment-method').value})});
          const orderLabel = `سفارش #${Number(result.order_id).toLocaleString('fa-IR')} · مبلغ نهایی ${money(result.amount_toman)}`;
          if (result.payment_instructions) showMessage(`${orderLabel}. ${result.payment_instructions}${result.cardholder ? ` · به نام ${result.cardholder}` : ''} — پس از پرداخت، در بخش سفارش‌ها کد پیگیری را ثبت کنید.`);
          else if (result.error) { const extra = result.payment_instructions ? ` ${result.payment_instructions}${result.cardholder ? ` · به نام ${result.cardholder}` : ''}` : ''; showMessage(`${orderLabel} ثبت شد اما صورتحساب ارسال نشد. ${result.error}${extra}`, true); }
          else showMessage(`${orderLabel} ثبت شد. ${result.message || ''}`);
          await loadOrders();
        } catch (error) { showMessage(error.message, true); }
        finally { button.disabled = false; }
      };
      card.append(button); root.append(card);
    }
  }
  async function loadOrders() {
    try {
      const {orders} = await api('/api/orders'); const root = $('#orders'); root.replaceChildren();
      if (!orders.length) { root.append(el('div', 'empty', 'سفارشی ثبت نشده است.')); return; }
      for (const order of orders) {
        const card = el('article', 'item-card'); const main = el('div', 'item-main');
        main.append(el('h3', '', `سفارش #${Number(order.id).toLocaleString('fa-IR')} · ${order.plan_name}`));
        main.append(el('p', '', `${statusNames[order.status] || order.status} · ${money(order.amount_toman)} · ${order.payment_method === 'bale' ? 'کیف‌پول بله' : 'کارت‌به‌کارت'}`));
        if (order.requested_gb) main.append(el('p', '', `حجم: ${Number(order.requested_gb).toLocaleString('fa-IR')} GB`));
        if (order.discount_toman || order.reseller_discount_toman) main.append(el('p', '', `تخفیف کد: ${money(order.discount_toman)} · تخفیف نمایندگی: ${money(order.reseller_discount_toman)}`));
        const actions = el('div', 'item-actions');
        if (order.status === 'awaiting_payment') {
          if (order.payment_method === 'bale') {
            const retry = el('button', 'button ghost', 'ارسال دوبارهٔ صورتحساب'); retry.onclick = () => changePayment(order.id, 'bale'); actions.append(retry);
            if (config.manual_enabled) { const manual = el('button', 'button ghost', 'کارت‌به‌کارت'); manual.onclick = () => changePayment(order.id, 'manual'); actions.append(manual); }
          } else {
            const form = el('form', 'receipt-form'); const input = el('input'); input.maxLength = 500; input.placeholder = 'کد پیگیری واریز'; input.required = true;
            const send = el('button', 'button', 'ثبت رسید'); send.type = 'submit'; form.append(input, send);
            form.onsubmit = async event => { event.preventDefault(); send.disabled = true; try { await api(`/api/orders/${order.id}/receipt`, {method: 'POST', body: JSON.stringify({reference: input.value.trim()})}); showMessage('کد پیگیری ثبت شد و برای بررسی ارسال شد.'); await loadOrders(); } catch (error) { showMessage(error.message, true); } finally { send.disabled = false; } };
            actions.append(form);
          }
        }
        card.append(main, actions); root.append(card);
      }
    } catch (error) { showMessage(error.message, true); }
  }
  async function changePayment(orderId, method) {
    try { const result = await api(`/api/orders/${orderId}/payment`, {method: 'POST', body: JSON.stringify({payment_method: method})});
      if (result.payment_instructions) showMessage(`روش کارت‌به‌کارت فعال شد. ${result.payment_instructions}${result.cardholder ? ` · به نام ${result.cardholder}` : ''}`); else showMessage(result.message || 'روش پرداخت به‌روزرسانی شد.'); await loadOrders();
    } catch (error) { showMessage(error.message, true); }
  }
  async function loadServices() {
    try {
      const {services} = await api('/api/services'); const root = $('#services'); root.replaceChildren();
      if (!services.length) { root.append(el('div', 'empty', 'سرویس تحویل‌شده‌ای ندارید.')); return; }
      for (const service of services) {
        const card = el('article', 'item-card'); const main = el('div', 'item-main');
        main.append(el('h3', '', `${service.plan_name} · سفارش #${Number(service.order_id).toLocaleString('fa-IR')}`), el('p', '', `خرید: ${service.created_at}`));
        const actions = el('div', 'item-actions'); const copy = el('button', 'button', 'کپی لینک سرویس');
        copy.onclick = async () => { try { await navigator.clipboard.writeText(service.link); showMessage('لینک سرویس کپی شد.'); } catch { showMessage(service.link); } };
        const show = el('button', 'button ghost', 'نمایش لینک'); show.onclick = () => showMessage(service.link);
        actions.append(copy, show); card.append(main, actions); root.append(card);
      }
    } catch (error) { showMessage(error.message, true); }
  }
  function appendPayoutSection(main, status) {
    const payoutForm = el('form', 'inline-form');
    const iban = el('input', 'volume-input'); iban.type = 'text'; iban.inputMode = 'text'; iban.autocomplete = 'off'; iban.maxLength = 32; iban.placeholder = 'شماره شبا IR…'; iban.setAttribute('aria-label', 'شماره شبا برای تسویه');
    const payout = el('button', 'button', 'درخواست تسویه'); payout.type = 'submit'; payout.disabled = Number(status.available_commission_toman || 0) <= 0;
    payoutForm.append(iban, payout); payoutForm.onsubmit = async event => {
      event.preventDefault(); payout.disabled = true;
      try { const result = await api('/api/resellers/payout', {method: 'POST', body: JSON.stringify({iban: iban.value})}); showMessage(`درخواست تسویهٔ ${money(result.amount_toman)} ثبت شد.`); currentUser = await api('/api/me'); await loadReseller(); }
      catch (error) { showMessage(error.message, true); payout.disabled = false; }
    };
    main.append(el('p', '', 'برای درخواست تسویه، شماره شبای حساب بانکی به نام خودتان را وارد کنید. شماره شبا به‌صورت رمزگذاری‌شده نگه‌داری می‌شود.'), payoutForm);
    const payoutRows = currentUser.payout_requests || [];
    if (payoutRows.length) {
      main.append(el('h4', '', 'درخواست‌های تسویه'));
      const payoutLabels = {pending: 'در انتظار بررسی', approved: 'تأییدشده و منتظر واریز', rejected: 'ردشده', paid: 'پرداخت‌شده'};
      for (const row of payoutRows) main.append(el('p', '', `درخواست #${Number(row.id).toLocaleString('fa-IR')} · ${money(row.amount_toman)} · ${payoutLabels[row.status] || row.status} · ${row.created_at}`));
    }
  }
  async function loadReseller() {
    const root = $('#reseller-status'); root.replaceChildren();
    const status = currentUser && currentUser.reseller || {};
    const main = el('div', 'item-main');
    if (status.active) {
      main.append(el('h3', '', 'نمایندگی شما فعال است'), el('p', '', `تخفیف پایه روی خریدهای حساب شما: ${Number(status.discount_percent || 0).toLocaleString('fa-IR')}٪`));
      main.append(el('p', '', `کد معرفی: ${status.referral_code || '—'} · پورسانت سفارش تحویل‌شده: ${Number(status.commission_percent || 0).toLocaleString('fa-IR')}٪`));
      main.append(el('p', '', `قابل تسویه: ${money(status.available_commission_toman)} · در صف: ${money(status.reserved_commission_toman)} · پرداخت‌شده: ${money(status.paid_commission_toman)}`));
      const botLink = config.telegram_bot_username
        ? `https://t.me/${config.telegram_bot_username}?start=ref_${encodeURIComponent(status.referral_code || '')}`
        : `${location.origin}/?ref=${encodeURIComponent(status.referral_code || '')}`;
      const link = el('a', 'button ghost', 'لینک معرفی'); link.href = botLink; link.target = '_blank'; link.rel = 'noopener noreferrer';
      const copyLink = el('button', 'button ghost', 'کپی لینک معرفی'); copyLink.onclick = async () => { try { await navigator.clipboard.writeText(botLink); showMessage('لینک معرفی کپی شد.'); } catch { showMessage(botLink); } };
      const referrals = el('div', 'item-actions'); referrals.append(link, copyLink); main.append(referrals);
      for (const item of status.plan_discounts || []) main.append(el('p', '', `${item.plan_name}: تخفیف اختصاصی ${Number(item.discount_percent).toLocaleString('fa-IR')}٪`));
      $('#reseller-apply').hidden = true;
    } else if (status.application_status === 'pending') {
      main.append(el('h3', '', 'درخواست در حال بررسی است'), el('p', '', 'پس از تصمیم واحد مالی، در همین صفحه و ربات تلگرام خبر می‌گیرید.'));
      $('#reseller-apply').hidden = true;
    } else if (Number(status.available_commission_toman || 0) > 0) {
      main.append(el('h3', '', 'نمایندگی غیرفعال است'), el('p', '', `ماندهٔ پورسانت قبلی: ${money(status.available_commission_toman)}. می‌توانید برای تسویهٔ این مانده درخواست بدهید.`));
      $('#reseller-apply').hidden = true;
    } else {
      main.append(el('h3', '', 'همکاری در فروش'), el('p', '', 'درخواست شما برای بررسی شرایط تخفیف و همکاری به واحد مالی ارسال می‌شود.'));
      $('#reseller-apply').hidden = false;
    }
    if (status.active || Number(status.available_commission_toman || 0) > 0) appendPayoutSection(main, status);
    root.append(main);
    $('#reseller-apply').onclick = async () => {
      const button = $('#reseller-apply'); button.disabled = true;
      try { await api('/api/resellers/apply', {method: 'POST', body: '{}'}); currentUser = await api('/api/me'); showMessage('درخواست برای بررسی ارسال شد.'); await loadReseller(); }
      catch (error) { showMessage(error.message, true); }
      finally { button.disabled = false; }
    };
  }
  async function loadAdmin() {
    try {
      const {stats, orders, reseller_applications: applications, active_resellers: resellers, reseller_payout_requests: payouts, plan_options: plans} = await api('/api/admin/summary'); const statsRoot = $('#admin-stats'); statsRoot.replaceChildren();
      const items = [['کاربران', stats.users], ['سفارش‌های تحویل‌شده', stats.paid_orders], ['فروش', money(stats.revenue)], ['در صف مالی', stats.pending]];
      for (const [label, value] of items) { const card = el('div', 'stat'); card.append(el('span', '', label), el('b', '', typeof value === 'number' ? Number(value).toLocaleString('fa-IR') : value)); statsRoot.append(card); }
      const root = $('#admin-orders'); root.replaceChildren();
      if (!orders.length) root.append(el('div', 'empty', 'سفارشی در صف بررسی نیست.'));
      for (const order of orders) {
        const card = el('article', 'item-card'); const main = el('div', 'item-main');
        main.append(el('h3', '', `سفارش #${Number(order.id).toLocaleString('fa-IR')} · ${order.plan_name}`));
        main.append(el('p', '', `${money(order.amount_toman)} · ${order.payment_method === 'bale' ? 'کیف‌پول بله' : 'کارت‌به‌کارت'} · کاربر ${Number(order.user_id).toLocaleString('fa-IR')}`));
        if (order.receipt_reference) main.append(el('p', '', `کد پیگیری: ${order.receipt_reference}`));
        else if (order.receipt_kind === 'photo') main.append(el('p', '', 'عکس رسید در گفتگوی ربات تلگرام برای مالی ارسال شده است.'));
        if (order.payment_method === 'bale') main.append(el('p', '', `تراکنش: ${order.bale_payment_state || 'نامشخص'} · ${order.bale_telegram_charge_id || 'شناسه ثبت نشده'} · ${order.bale_paid_at || ''}`));
        const actions = el('div', 'item-actions');
        const approve = el('button', 'button', 'تأیید و تحویل'); approve.onclick = () => adminAction(order.id, 'approve'); actions.append(approve);
        if (order.payment_method !== 'bale') { const reject = el('button', 'button danger', 'رد رسید'); reject.onclick = () => adminAction(order.id, 'reject'); actions.append(reject); }
        card.append(main, actions); root.append(card);
      }
      const apps = $('#reseller-apps'); apps.replaceChildren();
      if (!applications || !applications.length) apps.append(el('div', 'empty', 'درخواستی در صف بررسی نیست.'));
      for (const application of applications || []) {
        const card = el('article', 'item-card'); const main = el('div', 'item-main');
        main.append(el('h3', '', `کاربر ${Number(application.user_id).toLocaleString('fa-IR')}`), el('p', '', `${application.username ? `@${application.username} · ` : ''}${application.submitted_at}`));
        const actions = el('div', 'item-actions'); const percent = el('input', 'volume-input'); percent.type = 'number'; percent.min = '1'; percent.max = '90'; percent.value = '10'; percent.setAttribute('aria-label', 'درصد تخفیف پایه');
        const approve = el('button', 'button', 'تأیید'); approve.onclick = () => adminReseller(application.user_id, 'approve', Number(percent.value));
        const reject = el('button', 'button danger', 'رد درخواست'); reject.onclick = () => adminReseller(application.user_id, 'reject');
        actions.append(percent, approve, reject); card.append(main, actions); apps.append(card);
      }
      const resellerRoot = $('#active-resellers'); resellerRoot.replaceChildren();
      if (!resellers || !resellers.length) resellerRoot.append(el('div', 'empty', 'نمایندهٔ فعالی ثبت نشده است.'));
      for (const reseller of resellers || []) {
        const card = el('article', 'item-card'); const main = el('div', 'item-main');
        main.append(el('h3', '', `نماینده ${Number(reseller.user_id).toLocaleString('fa-IR')}${reseller.username ? ` · @${reseller.username}` : ''}`));
        main.append(el('p', '', `تخفیف عمومی: ${Number(reseller.discount_percent).toLocaleString('fa-IR')}٪ · فعال از ${reseller.created_at}`));
        main.append(el('p', '', `کد معرفی ${reseller.referral_code || '—'} · ماندهٔ قابل تسویه ${money(reseller.available_commission_toman)} · در صف ${money(reseller.reserved_commission_toman)} · پرداخت‌شده ${money(reseller.paid_commission_toman)}`));
        const actions = el('div', 'item-actions');
        const basePercent = el('input', 'volume-input'); basePercent.type = 'number'; basePercent.min = '1'; basePercent.max = '90'; basePercent.value = String(reseller.discount_percent); basePercent.setAttribute('aria-label', 'درصد تخفیف عمومی');
        const saveBase = el('button', 'button', 'ثبت عمومی'); saveBase.onclick = () => adminSetReseller(reseller.user_id, Number(basePercent.value), null);
        actions.append(basePercent, saveBase);
        const commissionPercent = el('input', 'volume-input'); commissionPercent.type = 'number'; commissionPercent.min = '0'; commissionPercent.max = '90'; commissionPercent.value = String(reseller.commission_percent || 0); commissionPercent.setAttribute('aria-label', 'درصد پورسانت معرفی');
        const saveCommission = el('button', 'button ghost', 'ثبت پورسانت'); saveCommission.onclick = () => adminSetCommission(reseller.user_id, Number(commissionPercent.value));
        actions.append(commissionPercent, saveCommission);
        if (plans && plans.length) {
          const planSelect = el('select', 'volume-input'); planSelect.setAttribute('aria-label', 'پلن');
          for (const plan of plans) { const option = document.createElement('option'); option.value = String(plan.id); option.textContent = plan.name; planSelect.append(option); }
          const planPercent = el('input', 'volume-input'); planPercent.type = 'number'; planPercent.min = '0'; planPercent.max = '90'; planPercent.value = '0'; planPercent.setAttribute('aria-label', 'تخفیف اختصاصی پلن');
          const syncPlanDiscount = () => { const selected = (reseller.plan_discounts || []).find(item => Number(item.plan_id) === Number(planSelect.value)); planPercent.value = selected ? String(selected.discount_percent) : '0'; };
          planSelect.addEventListener('change', syncPlanDiscount); syncPlanDiscount();
          const savePlan = el('button', 'button ghost', 'ثبت تخفیف پلن'); savePlan.onclick = () => adminSetReseller(reseller.user_id, Number(planPercent.value), Number(planSelect.value));
          actions.append(planSelect, planPercent, savePlan);
        }
        const disable = el('button', 'button danger', 'غیرفعال‌کردن'); disable.onclick = () => adminDisableReseller(reseller.user_id);
        actions.append(disable); card.append(main, actions); resellerRoot.append(card);
      }
      const payoutRoot = $('#reseller-payouts'); payoutRoot.replaceChildren();
      if (!payouts || !payouts.length) payoutRoot.append(el('div', 'empty', 'درخواست تسویه‌ای ثبت نشده است.'));
      const payoutStatus = {pending: 'در انتظار بررسی', approved: 'تأییدشده و منتظر واریز', rejected: 'ردشده', paid: 'پرداخت‌شده'};
      for (const payout of payouts || []) {
        const card = el('article', 'item-card'); const main = el('div', 'item-main');
        main.append(el('h3', '', `درخواست تسویه #${Number(payout.id).toLocaleString('fa-IR')} · نماینده ${Number(payout.reseller_user_id).toLocaleString('fa-IR')}${payout.username ? ` · @${payout.username}` : ''}`));
        main.append(el('p', '', `${money(payout.amount_toman)} · ${payoutStatus[payout.status] || payout.status} · ${payout.created_at}`));
        const ibanLabel = payout.iban || (['paid', 'rejected'].includes(payout.status) ? 'پس از پایان درخواست حذف شده است' : 'قابل رمزگشایی نیست');
        main.append(el('p', '', `شبا: ${ibanLabel}`));
        const actions = el('div', 'item-actions');
        if (payout.status === 'pending') {
          const approve = el('button', 'button', 'تأیید درخواست'); approve.onclick = () => adminReviewPayout(payout.id, 'approve');
          const reject = el('button', 'button danger', 'رد درخواست'); reject.onclick = () => adminReviewPayout(payout.id, 'reject'); actions.append(approve, reject);
        } else if (payout.status === 'approved') {
          const paid = el('button', 'button', 'ثبت واریز انجام‌شده'); paid.onclick = () => adminReviewPayout(payout.id, 'paid'); actions.append(paid);
        }
        card.append(main, actions); payoutRoot.append(card);
      }
    } catch (error) { showMessage(error.message, true); }
  }
  async function adminReseller(id, action, percent) {
    try { await api(`/api/admin/resellers/${id}/${action}`, {method: 'POST', body: action === 'approve' ? JSON.stringify({discount_percent: percent}) : '{}'}); showMessage('درخواست نمایندگی بررسی شد.'); await loadAdmin(); }
    catch (error) { showMessage(error.message, true); }
  }
  async function adminSetReseller(id, percent, planId) {
    const minimum = planId === null ? 1 : 0;
    if (!Number.isInteger(percent) || percent < minimum || percent > 90) { showMessage(`درصد تخفیف باید بین ${minimum} تا ۹۰ باشد.`, true); return; }
    try { await api(`/api/admin/resellers/${id}/discount`, {method: 'POST', body: JSON.stringify({discount_percent: percent, plan_id: planId})}); showMessage(percent === 0 && planId !== null ? 'تخفیف اختصاصی حذف شد و نرخ عمومی اعمال می‌شود.' : 'تخفیف نماینده ذخیره شد.'); await loadAdmin(); }
    catch (error) { showMessage(error.message, true); }
  }
  async function adminSetCommission(id, percent) {
    if (!Number.isInteger(percent) || percent < 0 || percent > 90) { showMessage('درصد پورسانت باید بین صفر تا ۹۰ باشد.', true); return; }
    try { await api(`/api/admin/resellers/${id}/commission`, {method: 'POST', body: JSON.stringify({commission_percent: percent})}); showMessage('درصد پورسانت ذخیره شد.'); await loadAdmin(); }
    catch (error) { showMessage(error.message, true); }
  }
  async function adminReviewPayout(id, action) {
    const prompts = {approve: 'درخواست تسویه و شماره شبا را تأیید می‌کنید؟', reject: 'درخواست تسویه را رد می‌کنید؟', paid: 'واریز بانکی انجام شده و ثبت آن قطعی است؟'};
    if (!window.confirm(prompts[action])) return;
    try { await api(`/api/admin/reseller-payouts/${id}/${action}`, {method: 'POST', body: '{}'}); showMessage('وضعیت درخواست تسویه به‌روزرسانی شد.'); await loadAdmin(); }
    catch (error) { showMessage(error.message, true); }
  }
  async function adminDisableReseller(id) {
    if (!window.confirm('نمایندگی و تخفیف‌های این حساب غیرفعال شود؟')) return;
    try { await api(`/api/admin/resellers/${id}/disable`, {method: 'POST', body: '{}'}); showMessage('نمایندگی غیرفعال شد.'); await loadAdmin(); }
    catch (error) { showMessage(error.message, true); }
  }
  async function adminAction(id, action) {
    if (!window.confirm(action === 'approve' ? 'سفارش را تأیید و سرویس را تحویل می‌دهید؟' : 'رسید دستی را رد می‌کنید؟')) return;
    try { await api(`/api/admin/orders/${id}/${action}`, {method: 'POST', body: '{}'}); showMessage('عملیات انجام شد.'); await loadAdmin(); }
    catch (error) { showMessage(error.message, true); }
  }
  async function start() {
    try { config = await (await fetch('/api/config', {cache: 'no-store'})).json(); }
    catch { config = {}; }
    const methodSelect = $('#payment-method');
    if (methodSelect) {
      const manual = methodSelect.querySelector('option[value="manual"]');
      const bale = methodSelect.querySelector('option[value="bale"]');
      if (manual) manual.hidden = !config.manual_enabled;
      if (bale) bale.hidden = !config.bale_enabled;
      if (!config.manual_enabled && config.bale_enabled) methodSelect.value = 'bale';
    }
    if (config.telegram_bot_username) {
      const botLink = $('#bot-link'); botLink.href = `https://t.me/${encodeURIComponent(config.telegram_bot_username)}`; botLink.hidden = false;
    }
    const webApp = window.Telegram && window.Telegram.WebApp;
    if (webApp && webApp.initData) { setBusy(true); await authenticateMiniApp(); setBusy(false); }
    await boot();
  }
  start();
})();

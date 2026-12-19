(() => {
  const form = document.querySelector('#setup-form');
  const status = document.querySelector('#status');
  const setupToken = location.hash.slice(1);
  history.replaceState(null, '', '/');
  if (!setupToken) {
    form.hidden = true;
    status.textContent = 'توکن نصب در این پیوند پیدا نشد؛ فرمان نصب‌گر را دوباره اجرا کنید.';
    return;
  }
  const mode = form.elements.bot_mode;
  const webhook = document.querySelector('#webhook-fields');
  const updateMode = () => { webhook.hidden = mode.value !== 'webhook'; };
  mode.addEventListener('change', updateMode); updateMode();
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const submit = form.querySelector('.submit'); submit.disabled = true; status.textContent = 'در حال اعتبارسنجی…';
    const get = name => form.elements[name].value.trim();
    const data = {
      bot_token: get('bot_token'), admin_ids: get('admin_ids'),
      telegram_bot_username: get('telegram_bot_username'),
      payment_instructions: get('payment_instructions'), payment_cardholder: get('payment_cardholder'),
      bale_bot_token: get('bale_bot_token'), bale_provider_token: get('bale_provider_token'), bale_bot_username: get('bale_bot_username'),
      support_username: get('support_username'), require_phone: form.elements.require_phone.checked,
      required_channel_id: get('required_channel_id'), required_channel_url: get('required_channel_url'),
      mini_app_url: get('mini_app_url'), web_bind_host: get('web_bind_host'), web_bind_port: get('web_bind_port'),
      panel_configs_json: get('panel_configs_json'), bot_mode: get('bot_mode'),
      webhook_public_url: get('webhook_public_url'), webhook_bind_host: get('webhook_bind_host'),
      webhook_bind_port: get('webhook_bind_port'), webhook_tls_cert_file: get('webhook_tls_cert_file'),
      webhook_tls_key_file: get('webhook_tls_key_file'),
    };
    try {
      const response = await fetch('/install', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Setup-Token': setupToken}, body: JSON.stringify(data), cache: 'no-store', credentials: 'same-origin'});
      const text = await response.text();
      let result = {}; try { result = JSON.parse(text); } catch {}
      if (!response.ok) throw new Error(result.error || text || 'ساخت تنظیمات انجام نشد.');
      form.hidden = true;
      status.textContent = result.message || 'تنظیمات ساخته شد. اکنون وابستگی‌ها را نصب و main.py را اجرا کنید.';
    } catch (error) {
      status.textContent = error.message;
      submit.disabled = false;
    }
  });
})();

// Windows 隔离实例的真实浏览器断言；仅接收测试进程管道中的临时值，不写入追踪文件。
const { chromium } = require('../frontend/node_modules/playwright');
const { readFileSync, existsSync } = require('node:fs');
const assert = require('node:assert/strict');

/**
 * 由 Python 回归调用，参数是测试实例输入。首轮中文、重启后英文登录同一管理员，
 * 校验本地网关实际返回的身份并进入控制台；失败时只报告步骤，最终关闭浏览器。
 */
async function verify({port, locale, email, password}) {
  const origin = `http://127.0.0.1:${port}`;
  const zh = locale === 'zh-CN';
  const options = existsSync(chromium.executablePath()) ? {} : {channel:'msedge'};
  const browser = await chromium.launch(options);
  try {
    const ctx = await browser.newContext({ locale });
    await ctx.addCookies([{ name: 'xhub_locale', value: locale, url: origin }]);
    const page = await ctx.newPage();
    page.setDefaultTimeout(45000);
    // 测试仅允许本机资源；不打印查询参数、请求体或响应正文。
    await ctx.route('**/*', route => new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
    page.on('response', response => {
      const path = new URL(response.url()).pathname;
      if (/login$|auth\/me$|ui-config$/.test(path)) console.log(response.request().method(), path, response.status());
    });
    page.on('pageerror', error => console.error('pageerror', error.name));
    await page.goto(`${origin}/login`, {waitUntil:'networkidle'});
    const user = page.getByPlaceholder(zh ? '请输入用户名' : 'Enter your username');
    const secret = page.getByPlaceholder(zh ? '请输入密码' : 'Enter your password');
    await user.fill(email);
    await secret.fill(password);
    const [login, identity] = await Promise.all([
      page.waitForResponse(r => r.url().startsWith(origin + '/gw/') && /\/v[23]\/login$/.test(r.url()) && r.request().method() === 'POST'),
      page.waitForResponse(r => r.url().startsWith(origin + '/gw/auth/me') && r.ok()),
      secret.press('Enter'),
    ]);
    assert.equal(login.status(), 200);
    const me = await identity.json();
    // 数据库为 admin，控制台接口使用 ConsoleRole 映射后的名称。
    assert.equal(me.user_role, 'proxy_admin');
    assert.ok(me.user_id);
    const shell = page.getByTestId('admin-shell');
    await shell.waitFor({state:'visible'});
    // 重载控制台后应继续从隔离网关读到当前用户，而非仅凭首次渲染判定成功。
    const [refreshed] = await Promise.all([
      page.waitForResponse(r => r.url().startsWith(origin + '/gw/auth/me') && r.ok()),
      page.reload({waitUntil:'domcontentloaded'}),
    ]);
    const current = await refreshed.json();
    assert.ok(current.user_id === me.user_id && current.user_role === 'proxy_admin');
    await shell.waitFor({state:'visible'});
    console.log(`PASS ${locale} login, auth/me, admin-shell`);
  } finally {
    await browser.close();
  }
}

verify(JSON.parse(readFileSync(0,'utf8'))).catch(error => {
  // 绝不转发浏览器输入、Cookie 或包含输入值的自动化步骤。
  const frame = error.stack?.split('\n').find(s => s.includes('windows_local_dev.cjs:'));
  console.error(error.name, frame?.match(/cjs:\d+/)?.[0]);
  process.exitCode = 1;
});

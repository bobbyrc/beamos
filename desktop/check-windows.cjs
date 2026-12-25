// Usage: node check-windows.cjs SETUP.exe  Installs the app, uses it, kills it, uninstalls it, and checks that nothing is left.
// It uses the app's real folders, so run it only on a CI machine.
const { execFileSync, spawn } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

if (process.env.CI !== 'true') { console.error('check-windows: only for CI'); process.exit(2); }
const setup = path.resolve(process.argv[2]);
const home = path.join(process.env.LOCALAPPDATA, 'Beamos'), exe = path.join(home, 'beamos-app.exe');
const state = path.join(process.env.LOCALAPPDATA, 'io.github.bobbyrc.beamos'), log = path.join(state, 'logs', 'beamos.log');

const read = () => (fs.existsSync(log) ? fs.readFileSync(log, 'utf8') : '');
const signedIn = count => () => read().split('app window signed in').length - 1 === count;
const powershell = command => execFileSync('powershell', ['-NoProfile', '-Command', command], { encoding: 'utf8' });
const processes = () => JSON.parse(powershell('ConvertTo-Json @(Get-CimInstance Win32_Process | Select-Object ProcessId, Name, ExecutablePath, CommandLine)'));
const ours = () => processes().filter(p => (p.ExecutablePath ?? '').toLowerCase().startsWith(home.toLowerCase()) || (p.CommandLine ?? '').includes(state));

async function until(what, check, seconds = 90) {
  const end = Date.now() + seconds * 1000;
  let last;
  while (Date.now() < end) {
    try { if (await check()) return console.log(`ok: ${what}`); } catch (error) { last = error; }
    await new Promise(resolve => setTimeout(resolve, 500));
  }
  throw new Error(`FAIL: ${what} ${last ?? ''}`);
}
const start = () => spawn(exe, { detached: true, stdio: 'ignore' });

async function main() {
  if (!fs.readFileSync(setup).includes('level="asInvoker"')) throw new Error('FAIL: the installer asks for an administrator');
  execFileSync(setup, ['/S']);
  await until('it installs without an administrator', () => fs.existsSync(exe));
  // Lets this script use the page. CI runs as an administrator, and there WebView2 ignores the environment variable for this.
  execFileSync('reg', ['add', 'HKLM\\Software\\Policies\\Microsoft\\Edge\\WebView2\\AdditionalBrowserArguments', '/v', 'beamos-app.exe', '/d', '--remote-debugging-port=9333', '/f']);
  // A plugin that is only a name, for its link to another site: no build should wait for GitHub's sign-in.
  fs.mkdirSync(path.join(state, 'plugins', 'installed', 'example'), { recursive: true });
  fs.writeFileSync(path.join(state, 'plugins', 'installed', 'example', 'beamos-plugin.json'), '{"name":"example","apiVersion":1,"title":"Example"}');
  fs.writeFileSync(path.join(state, 'plugins', 'plugins.json'), '{"plugins":{"example":{"repo":"https://github.com/example/example","commit":"","installedAt":"","private":false}}}');
  start();
  await until('the window signs in', signedIn(1));
  await until('the relay runs', () => read().includes('"event":"listening"'));
  await until('the hidden browser is downloaded', () => fs.readdirSync(path.join(state, 'browser')).some(name => name.startsWith('chromium_headless_shell-') && fs.existsSync(path.join(state, 'browser', name, 'INSTALLATION_COMPLETE'))));

  const browser = await chromium.connectOverCDP('http://127.0.0.1:9333');
  const page = browser.contexts()[0].pages()[0];
  await page.getByRole('link', { name: 'Plugins' }).click();
  const link = page.getByRole('link', { name: 'example/example' }), address = await link.getAttribute('href');
  await link.click();
  const opened = () => processes().filter(p => !/rundll32/i.test(p.Name) && (p.CommandLine ?? '').includes(address)).length;
  await until('a link to another site opens in the browser', () => opened() === 1);
  await new Promise(resolve => setTimeout(resolve, 2000));
  await until('and only once', () => opened() === 1, 1);
  if (browser.contexts()[0].pages().length !== 1 || !page.url().startsWith('http://127.0.0.1:')) throw new Error('FAIL: the link also opened in the app');

  start();
  await new Promise(resolve => setTimeout(resolve, 3000));
  await until('a second start only shows the first', () => ours().filter(p => p.Name === 'beamos-app.exe').length === 1 && signedIn(1)());
  await browser.close();
  powershell("(Get-Process beamos-app).CloseMainWindow()");
  await new Promise(resolve => setTimeout(resolve, 2000));
  start();
  await until('a closed window comes back signed in', signedIn(2));

  execFileSync(setup, ['/S']);
  start();
  await until('it can be installed again while it runs', signedIn(1)); // a new start begins a new log

  powershell('Stop-Process -Force -Name beamos-app');
  await until('after a crash nothing is left running', () => ours().length === 0, 20);
  execFileSync(path.join(home, 'uninstall.exe'), ['/S']);
  await until('it uninstalls', () => !fs.existsSync(home), 60);
}
main().then(() => process.exit(0), error => {
  console.error(error.message, `\n--- beamos.log\n${read()}\n---`, ours().map(p => `${p.ProcessId} ${p.CommandLine}`).join('\n'));
  process.exit(1);
});

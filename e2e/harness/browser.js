'use strict';
// Loads Playwright: $HARNESS_PLAYWRIGHT (a module path) first, then the
// standalone `playwright` package (CI: npm install --no-save --prefix e2e
// playwright@1.63.0), then @playwright/test if one is installed. PW_CHROMIUM_PATH pins a browser binary when the installed
// Playwright's own build is absent (e.g. a preinstalled Chromium).

function loadPlaywright() {
    const candidates = [process.env.HARNESS_PLAYWRIGHT, 'playwright', '@playwright/test'].filter(Boolean);
    const errors = [];
    for (const name of candidates) {
        try {
            return require(name);
        } catch (err) {
            if (err.code !== 'MODULE_NOT_FOUND') throw err;
            errors.push(`${name}: ${err.message.split('\n')[0]}`);
        }
    }
    throw new Error(`Playwright could not be loaded (run npm install --no-save --prefix e2e playwright@1.63.0, or set HARNESS_PLAYWRIGHT):\n  ${errors.join('\n  ')}`);
}

async function launchBrowser() {
    const { chromium } = loadPlaywright();
    const executablePath = process.env.PW_CHROMIUM_PATH || undefined;
    // A microphone that beeps, already allowed: only the voice note checks open it.
    const args = ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'];
    return chromium.launch({ headless: true, executablePath, args });
}

module.exports = { launchBrowser };

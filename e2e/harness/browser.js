'use strict';
// Loads Playwright: $HARNESS_PLAYWRIGHT (a module path) first, then the
// standalone `playwright` package, then the one bundled with e2e's
// @playwright/test. PW_CHROMIUM_PATH pins a browser binary when the installed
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
    throw new Error(`Playwright could not be loaded (run npm --prefix e2e ci, or set HARNESS_PLAYWRIGHT):\n  ${errors.join('\n  ')}`);
}

async function launchBrowser() {
    const { chromium } = loadPlaywright();
    const executablePath = process.env.PW_CHROMIUM_PATH || undefined;
    return chromium.launch({ headless: true, executablePath });
}

module.exports = { launchBrowser };

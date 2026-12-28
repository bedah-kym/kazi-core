'use strict';
// The code check for the parts of a chat (Backend/chatbot/static/js/rooms). A part may use what its room gives it and
// the language itself. Every other outside name fails, so a browser feature nobody thought of is closed by default.
// It stops accidents and shortcuts, not someone who means to get out: all scripts share one page.
// Run: npm install --no-save --prefix e2e eslint@10.17.0 && node e2e/harness/lint-rooms.js
const fs = require('fs');
const path = require('path');
const { ESLint } = require('eslint');

const ROOT = path.resolve(__dirname, '..', '..');
const PARTS = path.join(ROOT, 'Backend', 'chatbot', 'static', 'js', 'rooms');
const EXAMPLES = path.join(__dirname, 'fixtures', 'rooms');
const UNSEEN = ['no-samples.js', 'other-address.js']; // only chatbot/test_room_modules.py can tell

const WAY_OUT = '/^(ownerDocument|parentElement|parentNode|offsetParent|getRootNode|closest|nextSibling|nextElementSibling|previousSibling|previousElementSibling|defaultView|view|constructor|__proto__)$/';
const no = (selector, message) => ({ selector, message });
const config = [{
    files: ['**/*.js'],
    languageOptions: {
        sourceType: 'script',
        ecmaVersion: 2024,
        globals: { KaziRooms: 'readonly', globalThis: 'off', Function: 'off', eval: 'off' },
    },
    linterOptions: { noInlineConfig: true },
    rules: {
        'no-undef': 'error',
        'no-restricted-syntax': ['error',
            no('Program > :not(ExpressionStatement[expression.callee.object.name="KaziRooms"][expression.callee.property.name="module"])',
                'A file holds one KaziRooms.module({ ... }) and nothing beside it: every room would share that.'),
            no('Program > ExpressionStatement > CallExpression > .arguments:not(ObjectExpression)', 'Give KaziRooms.module a plain object.'),
            no('Property[key.name="mount"][method=false]', 'Write mount(room) { ... }. What stands around it is shared by every room.'),
            no(':function Identifier[name="KaziRooms"]', 'Use the room you were given.'),
            no(`Identifier[name=${WAY_OUT}]`, 'This leads out of the room. Use room.root and what is inside it.'),
            no(`Literal[value=${WAY_OUT}]`, 'This leads out of the room. Use room.root and what is inside it.'),
            no('ThisExpression', 'Use the room you were given.')],
    },
}];

async function main() {
    const eslint = new ESLint({ cwd: ROOT, overrideConfigFile: true, overrideConfig: config });
    const names = (folder) => fs.readdirSync(folder).filter((name) => name.endsWith('.js')).sort();
    const check = async (folder, name) => (await eslint.lintFiles([path.join(folder, name)]))[0].messages
        .map((found) => `${name}:${found.line} ${found.message}`);
    const wrong = [];
    for (const name of names(PARTS)) wrong.push(...await check(PARTS, name));
    for (const name of names(EXAMPLES)) { // the check itself: it lets the good example through and stops the bad ones
        const found = await check(EXAMPLES, name);
        const fine = name === 'good.js' || UNSEEN.includes(name);
        if (fine && found.length) wrong.push(`the check stops an example that is fine: ${found[0]}`);
        if (!fine && !found.length) wrong.push(`the check lets a bad example through: ${name}`);
    }
    if (wrong.length) {
        console.error(wrong.join('\n'));
        process.exit(1);
    }
    console.log(`lint-rooms: ${names(PARTS).length} part(s) keep to their room, ${names(EXAMPLES).length} examples told apart`);
}

main().catch((err) => { console.error(err); process.exit(1); });

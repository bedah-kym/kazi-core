// What every chat part must keep to, checked without its author writing a test: the shipped room host mounts the part
// in two rooms, its samples start work in one, another room is opened, and everything ends late. Then access to the
// room is lost with work under way. Reads { host, parts: { name: source } }, writes { name: [broken promises] }.
// With a `scenario`, code that is handed the open page and `settle`, it writes for each part what that gives back.
const vm = require('vm');
let focused = null;
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));

class El {
    constructor(tag) { Object.assign(this, { tag, className: '', id: '', value: '', hidden: false, style: {}, dataset: {}, attrs: {}, kids: [], words: '', heard: {}, parentElement: null }); }
    get textContent() { return this.words + this.kids.map((kid) => kid.textContent).join(''); }
    set textContent(words) { this.kids.slice().forEach((kid) => kid.remove()); this.words = String(words); }
    append(...els) { els.forEach((el) => { if (typeof el === 'string') { if (!this.kids.length) { this.words += el; return; } el = Object.assign(new El('#text'), { words: el }); } el.remove(); el.parentElement = this; this.kids.push(el); }); }
    appendChild(el) { this.append(el); return el; }
    prepend(el) { this.append(el); this.kids.unshift(this.kids.pop()); }
    replaceChildren(...els) { this.textContent = ''; this.append(...els); }
    focus() { focused = this; }
    get children() { return this.kids; }
    contains(el) { return this.all().includes(el); }
    insertBefore(el, before) { this.append(el); if (before) { this.kids.pop(); this.kids.splice(this.kids.indexOf(before), 0, el); } }
    // What is taken out of the page loses the focus, also when it is put back.
    remove() { if (this.contains(focused)) focused = null; if (this.parentElement) this.parentElement.kids = this.parentElement.kids.filter((kid) => kid !== this); this.parentElement = null; }
    setAttribute(name, value) { this.attrs[name] = String(value); }
    removeAttribute(name) { delete this.attrs[name]; }
    addEventListener(type, fn) { (this.heard[type] = this.heard[type] || []).push(fn); }
    fire(type) { (this.heard[type] || []).forEach((fn) => fn({ type, target: this, preventDefault() {}, stopPropagation() {} })); }
    all() { return [this, ...this.kids.flatMap((kid) => kid.all())]; }
    querySelectorAll(selector) { return this.all().slice(1).filter((el) => (selector.startsWith('.') ? el.className.split(' ').includes(selector.slice(1)) : el.tag === selector)); }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
    // All that a person can see, or that holds data.
    print() { return JSON.stringify([this.tag, this.className, this.id, this.words, this.value, this.hidden, this.style, this.dataset, this.attrs]) + this.kids.map((kid) => kid.print()).join(''); }
}

const settle = () => new Promise((resolve) => setImmediate(() => setImmediate(resolve)));

function open(part) {
    focused = null;
    const views = { 1: new El('div'), 2: new El('div') }, stage = new El('main');
    const page = { views, stage, sent: [], asked: [], timers: [], notices: [], left: [], errors: [], onScreen: null, focused: () => focused, samples: null, fixed: [], answers: {}, look() {} };
    stage.append(views[1], views[2]);
    const sandbox = {
        URL, Headers, AbortController, location: { origin: 'http://test' }, usernameGlobal: 'me', getCookie: () => 'token',
        console: { log() {}, warn() {}, error: (...args) => page.errors.push(args.map(String).join(' ')) },
        document: { body: stage, get activeElement() { return focused || stage; }, createElement: (tag) => new El(tag), querySelector: (selector) => views[page.onScreen].querySelector(selector) || views[page.onScreen] },
        setTimeout: (fn) => page.timers.push(fn), clearTimeout: (id) => { page.timers[id - 1] = () => {}; },
        fetch: (url, options) => new Promise((resolve, reject) => {
            const answer = (json) => resolve({ ok: true, status: 200, json: async () => json, text: async () => JSON.stringify(json) });
            const refuse = (json) => resolve({ ok: false, status: 409, json: async () => json });
            const asked = { url: String(url), answer, refuse, proof: options?.headers?.get?.('X-CSRFToken') === 'token' };
            page.asked.push(asked);
            options?.signal?.addEventListener('abort', () => { asked.cut = true; reject(new Error('aborted')); });
        }),
        KaziOverlay: { icon: () => new El('svg'), make: (id, title, className, into) => {
            const dialog = Object.assign(new El('dialog'), {
                id, open: false,
                showModal() { this.open = true; this.fire('kazi:open'); },
                close() { this.open = false; this.closedOnPage = Boolean(this.parentElement?.parentElement); },
            }), heading = new El('h2'), body = new El('div');
            heading.textContent = title;
            dialog.append(heading, body);
            into.append(dialog);
            return { dialog, heading, body };
        } },
        messageActions: { showToast: (text) => page.notices.push({ text, shown: page.onScreen }) },
    };
    sandbox.window = sandbox;
    vm.createContext(sandbox);
    vm.runInContext(input.host, sandbox);
    const { module } = sandbox.KaziRooms;
    sandbox.KaziRooms.module = (made) => { page.samples = made.samples || {}; page.fixed = made.fixed || []; page.answers = made.answers || {}; module(made); };
    vm.runInContext(part, sandbox);
    page.host = sandbox.KaziRooms;
    page.show = (id) => { page.onScreen = id; page.host.show(id); };
    for (const id of ['1', '2']) {
        const send = (frame) => { page.sent.push({ through: id, ...frame }); return true; };
        page.host.open(id, { view: views[id], name: () => `Room ${id}`, send, face: (shown) => send({ chatid: id, shown }), left: () => page.left.push(id) });
        views[id].append(page.host.aside(id)); // what is drawn there counts as the room's too
    }
    page.finish = async (words) => {
        for (let round = 0; round < 5; round += 1) { // what ends may start more
            page.asked.splice(0).forEach(({ url, answer, proof }) => { page.unproven = page.unproven || !proof; page.urls = [...(page.urls || []), url]; answer(page.answerTo(url, words)); });
            await settle();
            page.look();
            page.timers.forEach((fn, at) => { page.timers[at] = () => {}; fn(); });
            await settle();
            page.look();
        }
    };
    return page;
}

async function broken(part) {
    const found = new Set();
    for (const [mine, other] of [['1', '2'], ['2', '1']]) { // either may be the room that was made last
        const page = open(part), mark = `words-of-${mine}`;
        const marked = (value, own) => (typeof value === 'string' ? `${own} ${value}` : Array.isArray(value) ? value.map((inner) => marked(inner, own))
            : value && typeof value === 'object' ? Object.fromEntries(Object.entries(value).map(([key, inner]) => [key, page.fixed.includes(key) ? inner : marked(inner, own)])) : value);
        page.answerTo = (url, words) => {
            const known = page.answers[url.replace(/^.*\/rooms\/\d+\//, '')];
            return known ? marked(known, words) : { name: words, text: words, message: words };
        };
        const work = (room = mine) => {
            const own = `words-of-${room}`;
            Object.entries(page.samples).forEach(([type, frame]) => page.host.hear(room, type, { ...marked(frame, own), type }));
            page.views[room].all().forEach((el) => { if (['input', 'textarea'].includes(el.tag)) { el.value = `${own} typed`; el.fire('input'); } el.fire('click'); el.showModal?.(); });
        };
        await settle();
        for (let round = 0; round < 10; round += 1) { // what a part reads when its room opens: one room, then the other
            const [room, beside] = round % 2 ? [other, mine] : [mine, other];
            const quiet = page.views[beside].print();
            page.asked.splice(0).forEach((asked) => {
                const [, from] = asked.url.match(/^http:\/\/test\/chatbot\/api\/rooms\/([12])\//) || [];
                if (!from) found.add('it asked outside its room');
                if (from && from !== room) { page.asked.push(asked); return; } // its turn is next
                page.unproven = page.unproven || !asked.proof;
                asked.answer(page.answerTo(asked.url, `words-of-${room}`));
            });
            await settle();
            if (page.views[beside].print() !== quiet) found.add('it changed another room');
        }
        if (page.sent.some((frame) => frame.through !== frame.chatid)) found.add('it sent to another room');
        page.sent.length = 0;
        page.show(mine);
        const before = page.views[other].print(), blank = page.stage.print();
        let idle = true; // until it draws, sends, asks or speaks, at once or later
        page.look = () => { idle = idle && page.stage.print() === blank && !page.sent.length && !page.asked.length && !page.notices.length; };
        work();
        page.look();
        page.show(other); // with everything still under way
        await page.finish(mark);
        if (idle && !page.errors.length) found.add('it did nothing in this test: give it samples, and name in `fixed` the fields that choose what it does');
        if (page.views[other].print() !== before) found.add('it changed another room');
        if (page.stage.kids.length !== 2 || page.stage.words) found.add('it drew outside its room');
        if (page.sent.some((frame) => frame.through !== mine || frame.chatid !== mine)) found.add('it sent to another room');
        if ((page.urls || []).some((url) => !url.startsWith(`http://test/chatbot/api/rooms/${mine}/`))) found.add('it asked outside its room');
        if (page.unproven && !page.errors.length) found.add('it asked without proof of who asks');
        if (page.notices.some(({ text, shown }) => shown !== mine && !text.startsWith(`Room ${mine}: `))) found.add('a notice does not name its room');
        if (page.errors.length) found.add(`it failed: ${page.errors[0]}`);
        if (!found.size) { // then the other room does the same work: nothing it heard may come from the first
            const from = [page.sent.length, page.notices.length, (page.urls || []).length];
            work(other);
            await page.finish(`words-of-${other}`);
            const said = JSON.stringify([page.sent.slice(from[0]), page.notices.slice(from[1]), (page.urls || []).slice(from[2])]);
            if ((page.views[other].print() + said).includes(mark)) found.add('it carried words from one room to another');
        }
        page.show(mine);
        work();
        const sent = page.sent.length, notices = page.notices.length;
        page.show(other);
        page.host.close(mine); // access to it is lost, with work under way
        if (page.asked.some((asked) => !asked.cut)) found.add('its request went on after access was lost');
        await page.finish(mark);
        page.host.hear(mine, Object.keys(page.samples)[0], {});
        if (page.sent.length !== sent) found.add('it sent after access was lost');
        if (page.notices.length !== notices) found.add('it spoke after access was lost');
        if (page.stage.print().includes(mark)) found.add('its words are still there after access was lost');
    }
    return [...found];
}

process.on('unhandledRejection', () => {}); // of a part that asks outside its room: told by what it changed
(async () => {
    const result = {};
    const scenario = input.scenario && new (Object.getPrototypeOf(async () => {}).constructor)('page', 'settle', input.scenario);
    for (const [name, part] of Object.entries(input.parts)) {
        if (scenario) { result[name] = await scenario(open(part), settle); continue; }
        try { result[name] = await broken(part); } catch (error) { result[name] = [`it failed: ${error.message}`]; }
    }
    process.stdout.write(JSON.stringify(result));
})();

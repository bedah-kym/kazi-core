// The details panel: Who's here (js/rooms/people.js and links.js draw it), Activity, Notes, and Context (what Kazi is told in this chat, the other rooms it reads,
// and your own contacts).
class ContextPanel {
    constructor() {
        this.panel = document.getElementById('contextPanel');
        this.toggle = document.getElementById('contextPanelToggle');
        this.closeBtn = this.panel?.querySelector('.context-panel-close');
        this.roomId = window.currentRoomId || null;
        this.isAddingNote = false;
        this.isAddingContact = false;
        this.chosenTab = this.rememberedTab();
        this.tab = this.tabHere();
        this.activity = null;
        this.openActions = new Set();
        this.folds = {}; // what the person folded or unfolded in Activity
        this.runNames = {};
        this.actionBodies = {};
        this.contextData = null;
        this.ownContacts = []; // the reader's, as last loaded in this room
        this.allContacts = false; // shown, not only the first few
        this.openTexts = new Set(); // the long ones that are open: note ids, and 'summary'
        this.contactSearchTimeout = null;
        this._abortController = null;
        this._requestGeneration = 0;

        // The Context tab: each of these goes into what Kazi is told.
        this.sections = [
            { id: 'summary', label: 'Summary', icon: 'fa-brain' },
            { id: 'contacts', label: 'Contacts', icon: 'fa-address-book' },
        ];

        // Track loaded/expanded state per section
        this.sectionLoaded = {};
        this.sectionExpanded = {};

        this.init();
    }

    init() {
        if (!this.panel || !this.toggle) return;

        const SHEET = '(max-width: 1359.98px)'; // wider, it is a column (chat.css)
        this.panel.classList.remove('open'); // the page may have shown it already; the drawer opens it below
        this.drawer = window.KaziOverlay.drawer(this.panel, {
            button: this.toggle,
            backdrop: document.getElementById('contextBackdrop'),
            over: SHEET,
            onOpen: () => {
                this.toggle.classList.add('active');
                if (this.panel.dataset.loaded !== 'true') {
                    this.loadContext();
                } else if (this.tab === 'activity') {
                    this.loadActivity(); // nothing refreshes it while it is closed
                } else if (this.tab !== 'notes') {
                    window.KaziRooms.hear(this.roomId, 'panel', {}); // the parts of the room are seen again
                }
            },
            onClose: () => {
                this.toggle.classList.remove('active');
            },
        });

        // Only the person's own click is remembered. After the drawer's listeners: it closes at a new width.
        this.sheet = window.matchMedia(SHEET);
        this.columnKey = document.getElementById('chatApp').dataset.detailsKey;
        this.sheet.addEventListener('change', () => this.restoreColumn());
        this.toggle.addEventListener('click', () => this.rememberColumn());

        if (this.closeBtn) {
            this.closeBtn.addEventListener('click', () => this.closePanel());
        } else {
            this.panel.addEventListener('click', (e) => {
                if (e.target.closest('.context-panel-close')) {
                    this.closePanel();
                }
            });
        }

        this.restoreColumn();
        if (this.roomId && !this.isOpen) {
            this.loadContext();
        }

        this.panel.addEventListener('click', (e) => this.handlePanelClick(e));
        this.panel.addEventListener('toggle', (e) => this.actionToggled(e.target), true); // toggle does not bubble
        this.tabs = document.getElementById('contextPanelTabs');
        this.markTab();
        this.tabs?.addEventListener('keydown', (e) => this.moveTab(e));

        // Refresh context every 30 seconds (only fetches base data)
        setInterval(() => {
            if (this.isOpen && !this.isInUse()) {
                this.loadContext();
            }
        }, 30000);
    }

    // ----------------------------------------------------------------
    // Panel open/close
    // ----------------------------------------------------------------

    get isOpen() {
        return Boolean(this.drawer && this.drawer.isOpen);
    }

    closePanel() {
        this.drawer.close();
        this.rememberColumn();
    }

    // Drawing it again would take what is being typed. A tab nobody looks at can wait.
    isInUse() {
        const at = document.activeElement;
        return this.isAddingNote || this.isAddingContact || document.hidden
            || (this.panel.contains(at) && at.matches('input, textarea, select'));
    }

    rememberColumn() {
        if (this.sheet.matches) return;
        try { localStorage.setItem(this.columnKey, this.isOpen ? 'open' : 'closed'); }
        catch { /* storage is blocked: it starts closed next time */ }
    }

    restoreColumn() {
        if (this.sheet.matches) return;
        let left = null;
        try { left = localStorage.getItem(this.columnKey); }
        catch { /* storage is blocked: it stays closed */ }
        if (left === 'open') this.drawer.open();
    }

    // ----------------------------------------------------------------
    // Data loading
    // ----------------------------------------------------------------

    async loadContext() {
        const contentEl = document.getElementById('contextPanelContent');
        if (!contentEl || !this.roomId) return;

        // Cancel any in-flight request
        if (this._abortController) {
            this._abortController.abort();
        }
        this._abortController = new AbortController();
        const gen = ++this._requestGeneration;

        try {
            const response = await fetch(`/chatbot/api/rooms/${this.roomId}/context/`, {
                signal: this._abortController.signal,
            });
            if (gen !== this._requestGeneration) return; // stale
            if (!response.ok) throw new Error('Failed to fetch context');

            this.contextData = await response.json();
            if (gen !== this._requestGeneration) return; // stale
            this.renderContext();
            this.panel.dataset.loaded = 'true';
        } catch (error) {
            if (error.name === 'AbortError') return; // expected on room switch
            console.error('Context load error:', error);
            if (gen !== this._requestGeneration) return;
            this.contextFailed = true;
            if (['activity', 'people'].includes(this.tab)) this.renderContext(); // each has its own request
            else this.renderError();
        }
    }

    // ----------------------------------------------------------------
    // Accordion rendering
    // ----------------------------------------------------------------

    renderContext() {
        const contentEl = document.getElementById('contextPanelContent');
        if (!contentEl || this.isAddingNote || this.isAddingContact) return;

        this._holdFocus();
        if (this.tab === 'activity') {
            this.renderActivity();
            this.loadActivity();
            return;
        }
        if (this.tab === 'people') {
            const list = window.KaziRooms.aside(this.roomId);
            if (list && contentEl.firstChild !== list) contentEl.replaceChildren(list);
            window.KaziRooms.hear(this.roomId, 'panel', {});
            return;
        }
        if (!this.contextData) { // not here yet, or it failed: never "No notes yet"
            if (this.contextFailed) this.renderError();
            else contentEl.innerHTML = '<div class="context-loading"><div class="spinner"></div></div>';
            return;
        }
        if (this.tab === 'notes') {
            this._loadNotesSection(contentEl);
            this._giveFocusBack();
            return;
        }

        // Restore collapsed state from localStorage
        this._loadSectionState();

        let html = '';
        for (const section of this.sections) {
            const isExpanded = this.sectionExpanded[section.id] !== false; // open until the person folds it
            const badge = this._getSectionBadge(section.id);
            html += `
                <div class="context-section" data-section-id="${section.id}">
                    <div class="context-section-header ${isExpanded ? 'expanded' : ''}" data-toggle-section="${section.id}">
                        <div class="context-section-header-left">
                            <i class="fas ${section.icon} context-section-icon"></i>
                            <span class="context-section-label">${section.label}</span>
                            ${badge}
                        </div>
                        <i class="fas fa-chevron-down section-toggle"></i>
                    </div>
                    <div class="context-section-body ${isExpanded ? 'expanded' : ''}" id="section-body-${section.id}">
                        <div class="context-section-content" id="section-content-${section.id}">
                            <div class="context-loading"><div class="spinner"></div></div>
                        </div>
                    </div>
                </div>
            `;
        }
        // The other rooms Kazi reads come first. They stay while the rest is drawn again: someone may be on a button there.
        const links = window.KaziRooms?.aside(this.roomId, 'links');
        if (!links) contentEl.innerHTML = html;
        else {
            if (contentEl.firstChild !== links) contentEl.replaceChildren(links, document.createElement('div'));
            contentEl.lastChild.innerHTML = html;
            window.KaziRooms.hear(this.roomId, 'panel', {});
        }
        this.sectionLoaded = {}; // the folded ones are empty again

        for (const section of this.sections) {
            if (this.sectionExpanded[section.id] !== false) this.loadSection(section.id);
        }
    }

    // These buttons are drawn again with the text they belong to: the keyboard goes to the new one.
    _holdFocus() {
        const at = document.activeElement;
        if (at?.dataset?.wholeText) this.heldFocus = `[data-whole-text="${at.dataset.wholeText}"]`;
        else if (at?.dataset?.moreContacts !== undefined) this.heldFocus = '[data-more-contacts]';
        else this.heldFocus = null;
    }

    _giveFocusBack() {
        if (!this.heldFocus || document.activeElement !== document.body) return;
        this.panel.querySelector(this.heldFocus)?.focus();
    }

    _getSectionBadge(sectionId) {
        if (!this.contextData) return '';
        if (sectionId === 'contacts') {
            const count = this._allContacts().length;
            return `<span class="notes-count"${count ? '' : ' hidden'}>${this._contactCount()}</span>`;
        }
        return '';
    }

    toggleSection(sectionId) {
        const header = this.panel.querySelector(`[data-toggle-section="${sectionId}"]`);
        const body = this.panel.querySelector(`#section-body-${sectionId}`);
        if (!header || !body) return;

        const isExpanded = header.classList.contains('expanded');
        header.classList.toggle('expanded', !isExpanded);
        body.classList.toggle('expanded', !isExpanded);

        this.sectionExpanded[sectionId] = !isExpanded;
        this._saveSectionState();

        // Lazy load on first expand
        if (!isExpanded && !this.sectionLoaded[sectionId]) {
            this.loadSection(sectionId);
        }
    }

    async loadSection(sectionId) {
        const contentEl = this.panel.querySelector(`#section-content-${sectionId}`);
        if (!contentEl) return;

        this.sectionLoaded[sectionId] = true;

        switch (sectionId) {
            case 'contacts':
                await this._loadContactsSection(contentEl);
                break;
            case 'summary':
                this._loadSummarySection(contentEl);
                this._giveFocusBack();
                break;
        }
    }

    // ----------------------------------------------------------------
    // Section: Contacts (lazy)
    // ----------------------------------------------------------------

    async _loadContactsSection(contentEl) {
        const gen = this._requestGeneration;
        try {
            const response = await fetch(`/chatbot/api/contacts/?room_id=${this.roomId}`, {
                signal: this._abortController?.signal,
            });
            if (gen !== this._requestGeneration) return;
            if (!response.ok) throw new Error('Contacts not loaded');
            const own = (await response.json()).contacts || [];
            if (gen !== this._requestGeneration) return;
            this.ownContacts = own;
            const contacts = this._allContacts();
            contentEl.innerHTML = this._renderContactsContent(contacts);
            this._countContacts();
            this._giveFocusBack();
        } catch (err) {
            if (err.name === 'AbortError') return;
            console.error('Contacts load error:', err);
            contentEl.innerHTML = '<div class="receipts-empty">Could not load contacts.</div>';
        }
    }

    _allContacts() {
        const ids = new Set(this.ownContacts.map((contact) => contact.id));
        return this.ownContacts.concat((this.contextData?.contacts || []).filter((contact) => !ids.has(contact.id)));
    }

    _countContacts() {
        const badge = this.panel.querySelector('[data-toggle-section="contacts"] .notes-count');
        if (!badge) return;
        const count = this._allContacts().length;
        badge.textContent = this._contactCount();
        badge.hidden = !count;
    }

    // contact_api.py sends the first 50 of your own.
    _contactCount() {
        const count = this._allContacts().length;
        return this.ownContacts.length >= 50 ? `${count}+` : count;
    }

    _withListed(found, query) {
        const words = query.toLowerCase();
        const ids = new Set(found.map((contact) => contact.id));
        return found.concat(this._allContacts().filter((contact) => !ids.has(contact.id)
            && [contact.name, contact.email, contact.phone].some((text) => (text || '').toLowerCase().includes(words))));
    }

    _renderContactsContent(contacts) {
        return `
            <div class="contact-search-row">
                <input type="text" class="form-control form-control-sm contact-search" placeholder="Search contacts..." data-contact-search>
                <button class="btn btn-sm btn-outline-primary" data-add-contact>
                    <i class="fas fa-plus"></i>
                </button>
            </div>
            <div id="contactList">
                ${this._renderFewContacts(contacts)}
            </div>
        `;
    }

    _renderFewContacts(contacts) {
        const long = contacts.length > 5;
        const more = !long ? '' : `<button class="text-btn list-more" type="button" data-more-contacts aria-expanded="${this.allContacts}">${this.allContacts ? 'Show fewer' : `Show all ${this._contactCount()}`}</button>`;
        return this._renderContactList(long && !this.allContacts ? contacts.slice(0, 4) : contacts) + more;
    }

    _renderContactList(contacts) {
        if (!contacts || contacts.length === 0) {
            return `
                <div class="receipts-empty">
                    No contacts yet. Add one or let the AI save them automatically.
                </div>
            `;
        }
        return contacts.map(c => {
            const info = [c.email, c.phone].filter(Boolean).join(' / ') || 'No info';
            const globalIcon = !c.room_id ? '<i class="fas fa-globe text-muted ms-1 contact-scope-icon" title="All rooms"></i>' : '';
            return `
                <div class="contact-item" data-contact-id="${c.id}">
                    <div class="contact-item-main">
                        <div class="contact-item-name">${this.escapeHtml(c.name)}${globalIcon}</div>
                        <div class="contact-item-info">${this.escapeHtml(info)}</div>
                    </div>
                    ${c.mine === false ? '' : `<div class="contact-item-actions">
                        <button class="btn btn-sm btn-link contact-action-btn" data-delete-contact="${c.id}" title="Delete">
                            <i class="fas fa-trash-alt"></i>
                        </button>
                    </div>`}
                </div>
            `;
        }).join('');
    }

    async searchContacts(query) {
        const listEl = this.panel.querySelector('#contactList');
        if (!listEl) return;
        const call = this._contactCall = (this._contactCall || 0) + 1;
        if (!query) {
            listEl.innerHTML = this._renderFewContacts(this._allContacts());
            return;
        }

        const gen = this._requestGeneration;
        try {
            const url = `/chatbot/api/contacts/search/?room_id=${this.roomId}&q=${encodeURIComponent(query)}`;
            const response = await fetch(url, {
                signal: this._abortController?.signal,
            });
            if (gen !== this._requestGeneration) return;
            if (!response.ok) return;
            const found = (await response.json()).contacts || [];
            if (gen !== this._requestGeneration || call !== this._contactCall) return; // another room, or other words by now
            const contacts = this._withListed(found, query); // the server looks through your own only
            listEl.innerHTML = contacts.length ? this._renderContactList(contacts) : '<div class="receipts-empty">No contact with that name, email or phone.</div>';
        } catch (err) {
            if (err.name === 'AbortError') return;
            console.error('Contact search error:', err);
        }
    }

    showAddContactForm() {
        this.isAddingContact = true;
        const contentEl = document.getElementById('contextPanelContent');
        contentEl.innerHTML = `
            <div class="note-form-card">
                <div class="d-flex justify-content-between align-items-center mb-3">
                    <h6 class="m-0">New Contact</h6>
                    <button class="btn btn-sm btn-link text-muted" data-cancel-add-contact>Cancel</button>
                </div>
                <form id="addContactForm">
                    <div class="mb-2">
                        <input type="text" class="form-control form-control-sm" id="contactName" placeholder="Name *" required>
                    </div>
                    <div class="mb-2">
                        <input type="email" class="form-control form-control-sm" id="contactEmail" placeholder="Email">
                    </div>
                    <div class="mb-2">
                        <input type="text" class="form-control form-control-sm" id="contactPhone" placeholder="Phone">
                    </div>
                    <div class="mb-3">
                        <input type="text" class="form-control form-control-sm" id="contactLabel" placeholder="Label (e.g. colleague, client)">
                    </div>
                    <div class="form-check mb-3">
                        <input type="checkbox" class="form-check-input" id="contactGlobal">
                        <label class="form-check-label small" for="contactGlobal">
                            <i class="fas fa-globe me-1"></i> Available in all rooms
                        </label>
                    </div>
                    <button type="submit" class="btn btn-primary btn-sm w-100" data-submit-contact>
                        <i class="fas fa-save me-1"></i> Save Contact
                    </button>
                </form>
            </div>
        `;
    }

    async submitContact(formEl) {
        const name = document.getElementById('contactName')?.value?.trim();
        const email = document.getElementById('contactEmail')?.value?.trim();
        const phone = document.getElementById('contactPhone')?.value?.trim();
        const label = document.getElementById('contactLabel')?.value?.trim();
        const roomId = this.roomId;

        if (!name) return;

        const btn = formEl.querySelector('[data-submit-contact]');
        const originalText = btn.innerHTML;
        btn.disabled = true;
        btn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Saving...';

        try {
            const response = await fetch('/chatbot/api/contacts/', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': this.getCookie('csrftoken'),
                },
                body: JSON.stringify({
                    name, email, phone, label,
                    room_id: document.getElementById('contactGlobal')?.checked ? null : this.roomId,
                }),
            });
            if (!response.ok) throw new Error('Failed to save contact');
            if (roomId !== this.roomId) return; // another room's form may be open now

            this.isAddingContact = false;
            this.sectionLoaded['contacts'] = false;
            await this.loadContext();
        } catch (err) {
            console.error('Error saving contact:', err);
            btn.innerHTML = 'Error! Try again';
            btn.disabled = false;
            setTimeout(() => { btn.innerHTML = originalText; }, 2000);
        }
    }

    async deleteContact(contactId) {
        const roomId = this.roomId;
        try {
            const response = await fetch(`/chatbot/api/contacts/${contactId}/`, {
                method: 'DELETE',
                headers: { 'X-CSRFToken': this.getCookie('csrftoken') },
            });
            if (response.ok && roomId === this.roomId) {
                const el = this.panel.querySelector(`[data-contact-id="${contactId}"]`);
                if (el) el.remove();
                const stays = (contact) => String(contact.id) !== String(contactId);
                this.ownContacts = this.ownContacts.filter(stays);
                if (this.contextData?.contacts) this.contextData.contacts = this.contextData.contacts.filter(stays);
                this._countContacts();
                const search = this.panel.querySelector('[data-contact-search]');
                if (search && !search.value.trim()) this.searchContacts('');
            }
        } catch (err) {
            console.error('Error deleting contact:', err);
        }
    }

    // ----------------------------------------------------------------
    // Tabs
    // ----------------------------------------------------------------

    showTab(name) {
        if (this.isAddingNote || this.isAddingContact) {
            // A form with words in it is not thrown away by a click beside it.
            const typed = [...this.panel.querySelectorAll('form textarea, form input[type="text"], form input[type="email"]')]
                .find((field) => field.value.trim());
            if (typed) {
                typed.focus();
                return;
            }
            this.isAddingNote = this.isAddingContact = false;
        }
        this.tab = this.chosenTab = name;
        try { localStorage.setItem('kazi_panel_tab', name); }
        catch { /* storage is blocked: it starts on Activity next time */ }
        this.markTab();
        this.renderContext();
    }

    rememberedTab() {
        try {
            const name = localStorage.getItem('kazi_panel_tab');
            return ['people', 'activity', 'notes', 'context'].includes(name) ? name : 'activity';
        } catch {
            return 'activity';
        }
    }

    // Only a room that has had other people has a list of them.
    hasPeople() {
        return document.getElementById(`room-li-${this.roomId}`)?.dataset.shared === 'true';
    }

    tabHere() {
        return this.chosenTab === 'people' && !this.hasPeople() ? 'activity' : this.chosenTab;
    }

    peopleChanged(roomId) {
        if (String(roomId) === String(this.roomId)) this.markTab();
    }

    markTab() {
        this.tabs?.querySelectorAll('[data-tab]').forEach((button) => {
            if (button.dataset.tab === 'people') button.hidden = !this.hasPeople();
            const chosen = button.dataset.tab === this.tab;
            button.setAttribute('aria-selected', String(chosen));
            button.tabIndex = chosen ? 0 : -1;
            if (chosen) document.getElementById('contextPanelContent').setAttribute('aria-labelledby', button.id);
        });
    }

    moveTab(event) {
        const all = [...this.tabs.querySelectorAll('[data-tab]')].filter((button) => !button.hidden);
        const at = all.findIndex((button) => button.dataset.tab === this.tab);
        const to = { ArrowRight: (at + 1) % all.length, ArrowLeft: (at + all.length - 1) % all.length, Home: 0, End: all.length - 1 }[event.key];
        if (to === undefined) return;
        event.preventDefault();
        this.showTab(all[to].dataset.tab);
        all.find((button) => button.dataset.tab === this.tab).focus();
    }

    // ----------------------------------------------------------------
    // Activity: one line per action, the rest when it is opened
    // ----------------------------------------------------------------

    async loadActivity() {
        const gen = this._requestGeneration;
        const call = this._activityCall = (this._activityCall || 0) + 1;
        let next;
        try {
            const response = await fetch(`/chatbot/api/rooms/${this.roomId}/activity/`, {
                signal: this._abortController?.signal,
            });
            if (!response.ok) throw new Error('Failed to fetch activity');
            next = await response.json();
        } catch (error) {
            if (error.name === 'AbortError') return;
            console.error('Activity load error:', error);
            next = this.activity || { failed: true };
        }
        if (gen !== this._requestGeneration) return; // another room by now
        if (call !== this._activityCall) return; // a newer list was asked for
        const same = JSON.stringify(next) === JSON.stringify(this.activity);
        this.activity = next;
        if (!same) this.renderActivity();
    }

    // The chat calls this when an action ends or starts to wait.
    activityChanged(roomId) {
        if (String(roomId) !== String(this.roomId)) return;
        clearTimeout(this._activityTimer);
        this._activityTimer = setTimeout(() => {
            if (this.isOpen && this.tab === 'activity' && !this.isAddingNote && !this.isAddingContact) this.loadActivity();
        }, 500);
    }

    renderActivity() {
        const contentEl = document.getElementById('contextPanelContent');
        if (!contentEl || this.tab !== 'activity' || this.isAddingNote || this.isAddingContact) return;
        const data = this.activity;
        if (!data) {
            contentEl.innerHTML = '<div class="context-loading"><div class="spinner"></div></div>';
            return;
        }
        if (data.failed) {
            contentEl.innerHTML = '<div class="receipts-empty">Could not load what Kazi did. It tries again by itself.</div>';
            return;
        }
        if (!contentEl.querySelector('.activity-list')) {
            contentEl.innerHTML = `
                <div class="activity-waiting" hidden>Kazi is waiting for your answer in the chat.</div>
                <div class="activity-tools" hidden><button class="text-btn" type="button" data-quick-message="undo">Undo last</button></div>
                <div class="activity-list"></div>
                <div class="receipts-hint" hidden>Only the newest 50 actions are listed.</div>
            `;
        }
        contentEl.querySelector('.activity-waiting').hidden = !data.waiting;
        contentEl.querySelector('.activity-tools').hidden = !data.actions.some((action) => action.reversible);
        contentEl.querySelector('.receipts-hint').hidden = !data.more;
        this.placeActions(contentEl.querySelector('.activity-list'), data);
    }

    // One group per request, the newest first; inside it the steps in the order they ran, repeats as one line.
    groupActions(data) {
        const groups = new Map();
        data.actions.forEach((action) => {
            const key = action.turn || '';
            if (!groups.has(key)) groups.set(key, { key, at: action.created_at, steps: [] });
            groups.get(key).steps.unshift(action);
        });
        const list = [...groups.values()];
        list.forEach((group) => {
            const request = (data.requests || {})[group.key] || {};
            const total = request.steps || group.steps.length;
            const partial = total > group.steps.length; // its older steps are not in the list
            group.asked = request.asked || 'An earlier request';
            group.runs = [];
            group.steps.forEach((step) => {
                const same = ['summary', 'status', 'outcome', 'by_helper'];
                const run = group.runs[group.runs.length - 1];
                const repeat = run && !step.summary.endsWith('…') && same.every((name) => run[0][name] === step[name]);
                if (repeat) run.push(step);
                else group.runs.push([step]);
            });
            const tally = {};
            group.steps.forEach((step) => {
                const word = step.status === 'success' ? 'done'
                    : step.outcome === 'Failed or did not run' ? 'unclear'
                        : step.status === 'error' ? (step.outcome.startsWith('Failed') ? 'failed' : 'stopped')
                            : step.status === 'cancelled' ? (step.outcome === 'Undone' ? 'undone' : 'did not run') : 'unclear';
                tally[word] = (tally[word] || 0) + 1;
            });
            const oneEnd = group.steps.every((step) => step.outcome === group.steps[0].outcome);
            group.bad = ['failed', 'stopped'].filter((word) => tally[word]).map((word) => `${tally[word]} ${word}`).join(' · ');
            const others = ['did not run', 'undone', 'unclear'].filter((word) => tally[word]).map((word) => `${tally[word]} ${word}`);
            if (oneEnd && others.length) others.splice(0, others.length, group.steps[0].outcome);
            const now = { queued: 'still working', running: 'still working', committing: 'still working', paused: 'waiting for you' }[request.state];
            const quiet = !group.bad && !others.length;
            if (now) others.push(now);
            else if (request.partly_done) group.partly = 'partly done';
            else if (quiet && request.state !== 'completed') others.push(request.state === 'cancelled' ? 'then stopped' : 'did not finish');
            else if (quiet && !partial) others.push(total === 1 ? 'done' : 'all done');
            group.count = `${total} step${total === 1 ? '' : 's'}`;
            group.rest = others.join(' · ');
        });
        return list;
    }

    // What the person chose wins. Else the newest is open, and so is one they are in or read a step of.
    isUnfolded(key, steps, newest, el) {
        if (key in this.folds) return this.folds[key];
        if (el?.open && el.contains(document.activeElement)) return true;
        return newest || steps.some((step) => this.openActions.has(String(step.id)));
    }

    dayOf(value) {
        const at = new Date(value);
        const back = new Date();
        if (at.toDateString() === back.toDateString()) return 'Today';
        back.setDate(back.getDate() - 1);
        if (at.toDateString() === back.toDateString()) return 'Yesterday';
        return at.toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' });
    }

    // A run keeps its name while any of its steps is listed: the list loses its oldest step with every new one.
    nameRuns(runs) {
        const taken = new Set();
        return runs.map((run) => {
            const known = run.map((step) => this.runNames[step.id]).find((name) => name && !taken.has(name));
            const name = known || `run:${run[0].id}`;
            taken.add(name);
            run.forEach((step) => { this.runNames[step.id] = name; });
            return name;
        });
    }

    // What is there stays there: someone may be reading it. `rows` is [key, html for a new one, fill in].
    placeRows(parent, rows) {
        const keys = new Set(rows.map(([key]) => key));
        [...parent.children].forEach((el) => { if (!keys.has(el.dataset.key)) el.remove(); });
        const old = new Map([...parent.children].map((el) => [el.dataset.key, el]));
        // Moving a row drops its focus and its scroll: the others move around the one being read.
        const read = [...old.values()].find((el) => el.contains(document.activeElement))
            || [...old.values()].find((el) => el.querySelector('.receipt-item[open]'));
        let at = parent.firstElementChild;
        rows.forEach(([key, html, fill]) => {
            let el = old.get(key);
            while (el && el === read && at !== el) {
                const next = at.nextElementSibling;
                parent.appendChild(at);
                at = next;
            }
            if (el && el === at) at = at.nextElementSibling;
            else if (el) parent.insertBefore(el, at);
            else {
                const box = document.createElement('template');
                box.innerHTML = html;
                el = box.content.firstElementChild;
                el.dataset.key = key;
                parent.insertBefore(el, at);
            }
            fill(el);
        });
    }

    placeActions(list, data) {
        if (data.actions.length === 0) {
            list.innerHTML = this.renderReceipts([]);
            return;
        }
        const put = (el, text) => { if (el.textContent !== text) el.textContent = text; };
        const rows = [];
        let day = null;
        this.groupActions(data).forEach((group, index) => {
            const at = new Date(group.at);
            if (at.toDateString() !== day) {
                day = at.toDateString();
                rows.push([`day:${day}`, '<h3 class="activity-day"></h3>', (el) => put(el, this.dayOf(group.at))]);
            }
            rows.push([`turn:${group.key}`, `
                <details class="activity-group">
                    <summary>
                        <i class="fas fa-chevron-right" aria-hidden="true"></i>
                        <span class="activity-asked"></span>
                        <span class="activity-ends"><span></span><span class="activity-bad"></span><span class="activity-partly"></span><span></span></span>
                    </summary>
                    <div class="activity-steps"></div>
                </details>`, (el) => {
                const [count, bad, partly, rest] = el.querySelector('.activity-ends').children;
                put(el.querySelector('.activity-asked'), group.asked);
                put(count, group.count);
                put(bad, group.bad);
                put(partly, group.partly || '');
                put(rest, [group.rest, at.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })].filter(Boolean).join(' · '));
                this.placeRows(el.querySelector('.activity-steps'), this.nameRuns(group.runs).map((name, n) => this.runRow(name, group.runs[n])));
                el.open = this.isUnfolded(el.dataset.key, group.steps, index === 0, el);
            }]);
        });
        this.placeRows(list, rows);
    }

    // A step that ran once is a run too, without its own line: it can become a repeat without being drawn again.
    runRow(name, run) {
        return [name, '<details class="activity-run"><summary></summary><div></div></details>', (el) => {
            const [head, box] = el.children;
            this.placeRows(box, run.map((step) => [`step:${step.id}`, this.renderReceipts([step]), (row) => this.fillStep(row, step)]));
            const many = run.length > 1;
            el.classList.toggle('is-many', many);
            const first = box.firstElementChild.querySelector('.receipt-main');
            head.replaceChildren(...(many ? first.cloneNode(true).children : []));
            if (many) {
                const times = head.querySelector('.receipt-took');
                times.textContent = `${run.length} times`;
                times.removeAttribute('aria-hidden');
                head.querySelector('.receipt-meta').textContent = [run[0].outcome, run[0].by_helper ? 'by a helper' : ''].filter(Boolean).join(' · ');
                head.className = `receipt-main receipt-${run[0].status}`;
            }
            el.open = !many || this.isUnfolded(el.dataset.key, run, false, el);
        }];
    }

    fillStep(row, step) {
        const box = document.createElement('template');
        box.innerHTML = this.renderReceipts([step]);
        const fresh = box.content.firstElementChild;
        row.className = fresh.className;
        const [now, next] = [row, fresh].map((el) => el.querySelector('.receipt-main'));
        if (!now.isEqualNode(next)) now.replaceChildren(...next.children);
        if (!row.open && this.openActions.has(String(step.id))) row.open = true; // its toggle event fills it in
    }

    renderReceipts(receipts) {
        if (!receipts || receipts.length === 0) {
            return '<div class="receipts-empty">Nothing yet. What Kazi does in this chat is listed here.</div>';
        }
        return receipts.map(receipt => {
            const summary = receipt.summary || receipt.action || 'Action';
            const status = receipt.status || 'success';
            const cut = summary.indexOf(': ');
            const name = cut < 0 ? summary : summary.slice(0, cut);
            const command = ['run command', 'run shell', 'shell command'].includes(name);
            const verb = command ? 'Run' : name.charAt(0).toUpperCase() + name.slice(1);
            const mark = { success: 'fa-check', error: 'fa-times', cancelled: 'fa-minus' }[status] || 'fa-question';
            const took = typeof receipt.duration_ms === 'number'
                ? (receipt.duration_ms < 1000 ? '<1s' : `${Math.round(receipt.duration_ms / 1000)}s`) : '';
            const meta = [receipt.outcome || status, took, receipt.by_helper ? 'by a helper' : '', this.formatTimestamp(receipt.created_at)]
                .filter(Boolean).join(' · ');
            return `
                <details data-action-id="${this.escapeHtml(receipt.id)}" class="receipt-item receipt-${this.escapeHtml(status)}${command ? ' is-command' : ''}">
                    <summary class="receipt-main">
                        <span class="receipt-summary"><span class="receipt-verb">${this.escapeHtml(verb)}</span> <span class="receipt-target">${this.escapeHtml(cut < 0 ? '' : summary.slice(cut + 2))}</span></span>
                        <span class="receipt-took" aria-hidden="true">${this.escapeHtml(took)}</span>
                        <i class="fas ${mark} receipt-mark" aria-hidden="true"></i>
                        <span class="receipt-meta">${this.escapeHtml(meta)}</span>
                    </summary>
                    <div class="receipt-body"></div>
                </details>
            `;
        }).join('');
    }

    async actionToggled(row) {
        const id = row?.dataset?.actionId;
        if (!id) return;
        if (!row.open) {
            this.openActions.delete(id);
            return;
        }
        this.openActions.add(id);
        this.drawAction(row);
        if (this.actionBodies[id]) return;
        const roomId = this.roomId;
        let body;
        try {
            const response = await fetch(`/chatbot/api/rooms/${roomId}/activity/${id}/`);
            if (!response.ok) throw new Error('Failed to fetch the action');
            body = await response.json();
        } catch (error) {
            console.error('Action load error:', error);
            body = null;
        }
        if (roomId !== this.roomId) return;
        if (body) this.actionBodies[id] = body;
        const now = this.panel.querySelector(`[data-action-id="${id}"]`);
        if (now) this.drawAction(now, !body);
    }

    drawAction(row, failed) {
        const box = row.querySelector('.receipt-body');
        const body = this.actionBodies[row.dataset.actionId];
        const line = (className, text, tag = 'div') => {
            const el = document.createElement(tag);
            el.className = className;
            el.textContent = text;
            box.appendChild(el);
        };
        box.textContent = '';
        if (!body) {
            line('receipt-meta', failed ? 'Could not load this. Close it and open it again.' : 'Loading…');
            return;
        }
        [['Went in', body.input], ['Came out', body.output]].forEach(([label, text]) => {
            line('receipt-label', label);
            if (text === null) line('receipt-meta', 'Not readable any more.');
            else if (text === '') line('receipt-meta', 'Nothing.');
            else line('receipt-text', text, 'pre');
        });
        if (body.cut) line('receipt-meta', 'Shortened: the whole text was longer.');
        if (body.receipt_id) line('receipt-meta', `Receipt #${body.receipt_id}`);
    }

    // ----------------------------------------------------------------
    // Section: Notes (lazy, uses context data)
    // ----------------------------------------------------------------

    _loadNotesSection(contentEl) {
        const notes = this.contextData?.recent_notes || [];
        const hidden = notes.length > 0 && this.contextData.notes_total > notes.length;
        contentEl.innerHTML = `
            <div class="d-flex justify-content-end mb-2">
                <button class="btn btn-sm btn-outline-primary" data-add-note>
                    <i class="fas fa-plus me-1"></i> Add Note
                </button>
            </div>
            ${this.renderNotes(notes)}
            ${hidden ? `<div class="receipts-hint">These ${notes.length} matter most now. ${this.contextData.notes_total} are kept in this room.</div>` : ''}
        `;
    }

    // ----------------------------------------------------------------
    // Section: Summary (lazy, uses context data)
    // ----------------------------------------------------------------

    _loadSummarySection(contentEl) {
        const data = this.contextData || {};
        let html = `
            ${this.renderLong('context-summary-text', data.summary || 'No summary available yet. Keep chatting!', 'summary')}
        `;
        if (data.active_topics && data.active_topics.length > 0) {
            html += `
                <div class="context-summary-label mt-3">
                    <i class="fas fa-tags me-1"></i> Active Topics
                </div>
                <div class="note-tags">
                    ${data.active_topics.map(t => `<span class="note-tag">${this.escapeHtml(t)}</span>`).join('')}
                </div>
            `;
        }
        contentEl.innerHTML = html;
    }

    // ----------------------------------------------------------------
    // Note form (reused from original)
    // ----------------------------------------------------------------

    showAddNoteForm() {
        this.isAddingNote = true;
        const contentEl = document.getElementById('contextPanelContent');

        contentEl.innerHTML = `
            <div class="note-form-card">
                <div class="d-flex justify-content-between align-items-center mb-3">
                    <h6 class="m-0">New Note</h6>
                    <button class="btn btn-sm btn-link text-muted" data-cancel-add-note>Cancel</button>
                </div>
                <form id="addNoteForm">
                    <div class="mb-3">
                        <textarea class="form-control" id="noteContent" rows="3" placeholder="Enter decision, action item, or reminder..." required></textarea>
                    </div>
                    <div class="row g-2 mb-3">
                        <div class="col-6">
                            <label class="form-label small text-muted">Type</label>
                            <select class="form-select form-select-sm" id="noteType">
                                <option value="decision">Decision</option>
                                <option value="action_item">Action Item</option>
                                <option value="insight">Insight</option>
                                <option value="reminder">Reminder</option>
                                <option value="written" selected>General Note</option>
                            </select>
                        </div>
                        <div class="col-6">
                            <label class="form-label small text-muted">Priority</label>
                            <select class="form-select form-select-sm" id="notePriority">
                                <option value="low">Low</option>
                                <option value="medium" selected>Medium</option>
                                <option value="high">High</option>
                            </select>
                        </div>
                    </div>
                    <div class="form-check mb-3">
                        <input type="checkbox" class="form-check-input" id="notePrivate">
                        <label class="form-check-label small" for="notePrivate">
                            <i class="fas fa-lock me-1"></i> Private (room-only)
                        </label>
                    </div>
                    <button type="submit" class="btn btn-primary btn-sm w-100" data-submit-note>
                        <i class="fas fa-save me-1"></i> Save Note
                    </button>
                </form>
            </div>
        `;
    }

    cancelAddNote() {
        this.isAddingNote = false;
        this.loadContext();
    }

    cancelAddContact() {
        this.isAddingContact = false;
        this.loadContext();
    }

    async submitNote(formEl) {
        const content = document.getElementById('noteContent')?.value;
        const type = document.getElementById('noteType')?.value;
        const priority = document.getElementById('notePriority')?.value;
        const is_private = document.getElementById('notePrivate')?.checked || false;
        const roomId = this.roomId;
        if (!content) return;

        const btn = formEl.querySelector('[data-submit-note]');
        const originalText = btn.innerHTML;
        btn.disabled = true;
        btn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Saving...';

        try {
            if (!this.roomId) throw new Error('No room selected');
            const response = await fetch(`/chatbot/api/rooms/${this.roomId}/notes/`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': this.getCookie('csrftoken'),
                },
                body: JSON.stringify({ content, note_type: type, priority, is_private }),
            });
            if (!response.ok) throw new Error('Failed to save note');
            if (roomId !== this.roomId) return; // another room's form may be open now
            this.isAddingNote = false;
            await this.loadContext();
        } catch (error) {
            console.error('Error saving note:', error);
            btn.innerHTML = 'Error! Try again';
            btn.disabled = false;
            setTimeout(() => { btn.innerHTML = originalText; }, 2000);
        }
    }

    // ----------------------------------------------------------------
    // Render helpers
    // ----------------------------------------------------------------

    renderNotes(notes) {
        if (!notes || notes.length === 0) {
            return `
                <div class="notes-empty">
                    <i class="fas fa-note-sticky"></i>
                    <p>No notes yet.<br>AI will extract important points, or you can add one manually.</p>
                </div>
            `;
        }
        return notes.map(note => `
            <div class="note-card">
                <div class="note-card-header">
                    <span class="note-type-badge note-type-${this.escapeHtml(note.type)}">
                        ${this.getNoteIcon(note.type)} ${this.escapeHtml(this.formatNoteType(note.type))}
                        ${note.is_private ? '<i class="fas fa-lock text-muted ms-1 note-private-icon" title="Private (room-only)"></i>' : ''}
                    </span>
                    <span class="note-priority note-priority-${this.escapeHtml(note.priority)}"
                          title="${this.escapeHtml(note.priority)} priority"></span>
                </div>
                ${this.renderLong('note-content', note.content, note.id)}
                <div class="d-flex justify-content-between align-items-center mt-2">
                    <small class="text-muted" style="font-size: 0.7em;">
                        ${new Date(note.created_at || Date.now()).toLocaleDateString()}
                    </small>
                </div>
            </div>
        `).join('');
    }

    // A long text starts with its first lines. Every text is there for the search in the page.
    renderLong(className, text, id) {
        const long = text.length > 280 || text.split('\n').length > 6;
        const open = this.openTexts.has(String(id));
        const word = open ? 'Show less' : 'Show more';
        return `<div class="${className}${long && !open ? ' is-long' : ''}">${this.escapeHtml(text)}</div>`
            + (long ? `<button class="text-btn long-more" type="button" data-whole-text="${this.escapeHtml(id)}" aria-expanded="${open}" aria-label="${word}: ${this.escapeHtml(text.slice(0, 40))}">${word}</button>` : '');
    }

    getNoteIcon(type) {
        const icons = {
            'decision': '<i class="fas fa-check-circle"></i>',
            'action_item': '<i class="fas fa-tasks"></i>',
            'insight': '<i class="fas fa-lightbulb"></i>',
            'reminder': '<i class="fas fa-bell"></i>',
            'reference': '<i class="fas fa-bookmark"></i>',
            'written': '<i class="fas fa-pen"></i>'
        };
        return icons[type] || '<i class="fas fa-note-sticky"></i>';
    }

    formatNoteType(type) {
        return type.split('_').map(word =>
            word.charAt(0).toUpperCase() + word.slice(1)
        ).join(' ');
    }

    renderError() {
        const contentEl = document.getElementById('contextPanelContent');
        if (!contentEl || this.isAddingNote || this.isAddingContact) return; // a form keeps what is typed in it
        contentEl.innerHTML = `
            <div class="notes-empty">
                <i class="fas fa-exclamation-triangle"></i>
                <p>Failed to load context.<br>Please check your connection.</p>
                <button class="btn btn-sm btn-outline-secondary mt-2" onclick="window.contextPanel.loadContext()">
                    Try Again
                </button>
            </div>
        `;
    }

    // ----------------------------------------------------------------
    // Event delegation
    // ----------------------------------------------------------------

    handlePanelClick(event) {
        const fold = event.target.closest('summary')?.parentElement;
        if (fold?.matches('.activity-group, .activity-run')) {
            this.folds[fold.dataset.key] = !fold.open; // the click changes it right after this
            return;
        }

        const tab = event.target.closest('[data-tab]');
        if (tab) {
            this.showTab(tab.dataset.tab);
            return;
        }

        // Section toggle
        const sectionHeader = event.target.closest('[data-toggle-section]');
        if (sectionHeader) {
            event.preventDefault();
            this.toggleSection(sectionHeader.dataset.toggleSection);
            return;
        }

        // Quick messages
        const quickBtn = event.target.closest('[data-quick-message]');
        if (quickBtn) {
            event.preventDefault();
            this.sendQuickMessage(quickBtn.dataset.quickMessage);
            return;
        }

        // Add note button
        if (event.target.closest('[data-add-note]')) {
            event.preventDefault();
            this.showAddNoteForm();
            return;
        }

        // Cancel add note
        if (event.target.closest('[data-cancel-add-note]')) {
            event.preventDefault();
            this.cancelAddNote();
            return;
        }

        // Submit note form
        const noteForm = event.target.closest('#addNoteForm');
        if (noteForm && event.target.closest('[data-submit-note]')) {
            event.preventDefault();
            this.submitNote(noteForm);
            return;
        }

        const whole = event.target.closest('[data-whole-text]');
        if (whole) {
            const open = whole.getAttribute('aria-expanded') !== 'true';
            whole.previousElementSibling.classList.toggle('is-long', !open);
            whole.setAttribute('aria-expanded', String(open));
            if (open) this.openTexts.add(whole.dataset.wholeText);
            else this.openTexts.delete(whole.dataset.wholeText);
            whole.textContent = open ? 'Show less' : 'Show more';
            whole.setAttribute('aria-label', whole.getAttribute('aria-label').replace(/^Show (more|less)/, whole.textContent));
            return;
        }

        if (event.target.closest('[data-more-contacts]')) {
            this.allContacts = !this.allContacts;
            this.searchContacts('');
            this.panel.querySelector('[data-more-contacts]')?.focus(); // it was drawn again
            return;
        }

        // Add contact button
        if (event.target.closest('[data-add-contact]')) {
            event.preventDefault();
            this.showAddContactForm();
            return;
        }

        // Cancel add contact
        if (event.target.closest('[data-cancel-add-contact]')) {
            event.preventDefault();
            this.cancelAddContact();
            return;
        }

        // Submit contact form
        const contactForm = event.target.closest('#addContactForm');
        if (contactForm && event.target.closest('[data-submit-contact]')) {
            event.preventDefault();
            this.submitContact(contactForm);
            return;
        }

        // Delete contact
        const deleteBtn = event.target.closest('[data-delete-contact]');
        if (deleteBtn) {
            event.preventDefault();
            this.deleteContact(deleteBtn.dataset.deleteContact);
            return;
        }

    }

    // Handle input events (search debounce)
    _setupInputListeners() {
        this.panel.addEventListener('input', (e) => {
            if (e.target.matches('[data-contact-search]')) {
                clearTimeout(this.contactSearchTimeout);
                this.contactSearchTimeout = setTimeout(() => {
                    this.searchContacts(e.target.value.trim());
                }, 300);
            }
        });
    }

    // ----------------------------------------------------------------
    // Section state persistence
    // ----------------------------------------------------------------

    _sectionStateKey() {
        return this.roomId ? `ctx_sections_${this.roomId}` : 'ctx_sections_default';
    }

    _loadSectionState() {
        try {
            const stored = localStorage.getItem(this._sectionStateKey());
            if (stored) {
                this.sectionExpanded = JSON.parse(stored);
            } else {
                this.sectionExpanded = {};
            }
        } catch {
            this.sectionExpanded = {};
        }
    }

    _saveSectionState() {
        try {
            localStorage.setItem(this._sectionStateKey(), JSON.stringify(this.sectionExpanded));
        } catch { /* ignore */ }
    }

    // ----------------------------------------------------------------
    // Utilities
    // ----------------------------------------------------------------

    sendQuickMessage(message) {
        if (!message) return;
        const socket = window.getCurrentSocket ? window.getCurrentSocket() : null;
        if (!socket || socket.readyState !== WebSocket.OPEN) {
            console.warn('Socket not ready for quick message');
            return;
        }
        socket.send(JSON.stringify({
            message,
            from: window.usernameGlobal,
            command: 'new_message',
            chatid: window.currentRoomId,
            reply_to: null,
        }));
    }

    formatTimestamp(value) {
        if (!value) return 'just now';
        try {
            const at = new Date(value);
            const day = at.toDateString() === new Date().toDateString() ? {} : { month: 'short', day: 'numeric' };
            return at.toLocaleString([], { ...day, hour: 'numeric', minute: '2-digit' });
        }
        catch { return 'just now'; }
    }

    escapeHtml(text) {
        const div = document.createElement('div');
        div.textContent = text == null ? '' : String(text);
        return div.innerHTML.split('"').join('&quot;').split("'").join('&#39;');
    }

    getCookie(name) {
        let cookieValue = null;
        if (document.cookie && document.cookie !== '') {
            const cookies = document.cookie.split(';');
            for (let i = 0; i < cookies.length; i++) {
                const cookie = cookies[i].trim();
                if (cookie.substring(0, name.length + 1) === (name + '=')) {
                    cookieValue = decodeURIComponent(cookie.substring(name.length + 1));
                    break;
                }
            }
        }
        return cookieValue;
    }

    updateRoom(newRoomId) {
        if (!newRoomId || this.roomId === newRoomId) return;
        this.roomId = newRoomId;
        this.tab = this.tabHere();
        this.markTab();

        // Cancel in-flight requests immediately
        this._requestGeneration++;
        if (this._abortController) {
            this._abortController.abort();
            this._abortController = null;
        }

        // Full state reset
        this.contextData = null;
        this.ownContacts = [];
        this.contextFailed = false;
        this.allContacts = false;
        this.openTexts.clear();
        clearTimeout(this.contactSearchTimeout);
        this.activity = null;
        this.openActions.clear();
        this.folds = {};
        this.runNames = {};
        this.actionBodies = {};
        this.sectionLoaded = {};
        this.sectionExpanded = {};
        this.isAddingNote = false;
        this.isAddingContact = false;

        if (this.panel) {
            this.panel.dataset.loaded = 'false';
            const contentEl = document.getElementById('contextPanelContent');
            if (contentEl) {
                contentEl.innerHTML = '<div class="context-loading"><div class="spinner"></div></div>';
            }
        }

        if (this.isOpen) {
            this.loadContext();
        }
    }
}


// Initialize on page load and expose to window for onClick handlers
document.addEventListener('DOMContentLoaded', () => {
    window.contextPanel = new ContextPanel();
    // Setup input listeners after init
    window.contextPanel._setupInputListeners();
});

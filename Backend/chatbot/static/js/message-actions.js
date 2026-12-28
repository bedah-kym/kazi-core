/**
 * Message Actions - Dropdown menu and action handlers
 * Handles pin, reply, retry, and document upload functionality
 */

class MessageActions {
    constructor() {
        this.uploadModal = null;
        this.currentQuota = null;
        this.init();
    }

    init() {
        // Create upload modal
        this.createUploadModal();

        // Fetch initial quota
        this.fetchQuota();

        // Delegated click handling for message action buttons and menu items.
        // Using delegation avoids attaching listeners per-message and prevents
        // issues where only the first message's listeners worked.
        document.addEventListener('click', (e) => {
            const item = e.target.closest('.message-actions-item');
            if (item) {
                e.stopPropagation();
                const action = item.dataset.action;
                // Prefer explicit data-message-id on the item, fall back to parent button
                const msgId = item.dataset.messageId || item.closest('.message-actions-dropdown')?.querySelector('.message-actions-btn')?.dataset.messageId;

                switch (action) {
                    case 'pin':
                        this.pinMessage(msgId, item.dataset.messageContent || null);
                        break;
                    case 'reply':
                        this.replyToMessage(msgId, item.dataset.messageContent || null);
                        break;
                    case 'retry':
                        this.retryMessage(msgId);
                        break;
                    case 'upload':
                        this.openUploadModal();
                        break;
                }
                return;
            }
        });
    }

    /**
     * Add dropdown to AI message
     */
    addDropdownToMessage(messageElement, messageId, messageContent, isAIMessage, isFailed, roomId) {
        if (!isAIMessage) return; // Only add to AI messages

        const menuId = `${roomId}-${messageId}`; // the message's room, which may not be the one on screen

        // Ensure parent has position relative for proper dropdown positioning
        messageElement.style.position = 'relative';

        const dropdown = document.createElement('div');
        dropdown.className = 'message-actions-dropdown';
        dropdown.innerHTML = `
            <button type="button" class="message-actions-btn" popovertarget="actions-menu-${menuId}" aria-expanded="false" aria-label="Message actions" data-message-id="${messageId}" data-room-id="${roomId}">
                <i class="fas fa-ellipsis-v"></i>
            </button>
            <div class="menu message-actions-menu" id="actions-menu-${menuId}" data-menu-id="${menuId}" popover>
                <button type="button" class="menu-item message-actions-item" data-action="pin" data-message-id="${messageId}" data-room-id="${roomId}">
                    <i class="fas fa-thumbtack"></i>
                    Pin to Notes
                </button>
                <button type="button" class="menu-item message-actions-item" data-action="reply" data-message-id="${messageId}" data-room-id="${roomId}">
                    <i class="fas fa-reply"></i>
                    Reply
                </button>
                ${isFailed ? `
                <button type="button" class="menu-item is-danger message-actions-item" data-action="retry" data-message-id="${messageId}" data-room-id="${roomId}">
                    <i class="fas fa-redo"></i>
                    Retry
                </button>
                ` : ''}
                <button type="button" class="menu-item message-actions-item" data-action="upload" data-room-id="${roomId}">
                    <i class="fas fa-upload"></i>
                    Upload Document
                </button>
            </div>
        `;

        // Attach the dropdown DOM to the message element. Event handling is
        // done via delegation (document click listener in init()) so we don't
        // add per-message listeners here.
        // Add message content as a data attribute on menu items where needed
        // to allow the delegated handler to access it.
        // Ensure action items carry the message id/content where appropriate.
        const menu = dropdown.querySelector('.message-actions-menu');
        if (menu) {
            menu.querySelectorAll('.message-actions-item').forEach(item => {
                if (!item.dataset.messageId) item.dataset.messageId = messageId;
                if (!item.dataset.messageContent) item.dataset.messageContent = messageContent || '';
                if (!item.dataset.roomId) item.dataset.roomId = roomId;
            });
        }

        messageElement.appendChild(dropdown);
    }

    /**
     * Pin message to notes
     */
    async pinMessage(messageId, messageContent) {
        if (!window.currentRoomId) return;

        try {
            const response = await fetch(`/chatbot/api/rooms/${window.currentRoomId}/messages/${messageId}/pin/`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': getCookie('csrftoken')
                },
                body: JSON.stringify({
                    message_content: messageContent  // Send decrypted content
                })
            });

            const data = await response.json();

            if (response.ok) {
                this.showToast('Message pinned to notes!', 'success');

                // Refresh context panel if it's open
                if (window.contextPanel && window.contextPanel.isOpen) {
                    window.contextPanel.loadContext();
                }
            } else {
                this.showToast(data.error || 'Failed to pin message', 'error');
            }
        } catch (error) {
            console.error('Pin error:', error);
            this.showToast('Network error. Please try again.', 'error');
        }
    }

    /**
     * Reply to message
     */
    async replyToMessage(messageId, messageContent) {
        const roomId = window.currentRoomId;
        if (!roomId) return;

        try {
            const response = await fetch(`/chatbot/api/rooms/${roomId}/messages/${messageId}/reply/`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': getCookie('csrftoken')
                },
                body: JSON.stringify({
                    message_content: messageContent  // Send decrypted content
                })
            });

            const data = await response.json();
            if (roomId !== window.currentRoomId) return; // the message box is another room's now

            if (response.ok) {
                // Pre-fill input with reply
                const input = document.getElementById('chat-message-input');
                if (input) {
                    input.value = data.reply_prefix;
                    input.focus();
                }
                window.replyToMessageId = messageId;
            } else {
                this.showToast(data.error || 'Failed to create reply', 'error');
            }
        } catch (error) {
            console.error('Reply error:', error);
            this.showToast('Network error. Please try again.', 'error');
        }
    }

    /**
     * Retry failed AI message
     */
    async retryMessage(messageId) {
        if (!window.currentRoomId) return;

        try {
            const response = await fetch(`/chatbot/api/rooms/${window.currentRoomId}/messages/${messageId}/retry/`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': getCookie('csrftoken')
                }
            });

            const data = await response.json();

            if (response.ok) {
                this.showToast('Retrying AI response...', 'success');
                // TODO: Trigger WebSocket retry in consumers.py
            } else {
                this.showToast(data.error || 'Failed to retry', 'error');
            }
        } catch (error) {
            console.error('Retry error:', error);
            this.showToast('Network error. Please try again.', 'error');
        }
    }

    /**
     * Create upload modal
     */
    createUploadModal() {
        const { dialog, body } = window.KaziOverlay.make('uploadModal', 'Upload a document', 'is-sheet upload-modal');
        body.innerHTML = `
                <div class="upload-quota-info">
                    <span class="upload-quota-label">Uploads remaining:</span>
                    <span class="upload-quota-count" id="quotaCount">Loading...</span>
                </div>
                
                <div class="upload-restrictions">
                    <strong>Supported files:</strong> PDFs (max 10MB) and Images (max 5MB)
                </div>
                
                <button type="button" class="upload-dropzone" id="uploadDropzone">
                    <i class="fas fa-cloud-upload-alt"></i>
                    <span class="upload-dropzone-text">Click to upload or drag and drop</span>
                    <span class="upload-dropzone-hint">PDF, JPG, PNG, GIF, WebP</span>
                </button>
                
                <input type="file" id="fileUploadInput" accept=".pdf,.jpg,.jpeg,.png,.gif,.webp" style="display: none;">
                
                <div class="upload-preview" id="uploadPreview" style="display: none;"></div>
        `;

        this.uploadModal = dialog;
        dialog.addEventListener('close', () => {
            document.getElementById('uploadPreview').style.display = 'none';
            document.getElementById('fileUploadInput').value = '';
        });

        // Setup dropzone
        const dropzone = document.getElementById('uploadDropzone');
        const fileInput = document.getElementById('fileUploadInput');

        dropzone.addEventListener('click', () => fileInput.click());

        fileInput.addEventListener('change', (e) => {
            if (e.target.files.length > 0) {
                this.handleFileSelect(e.target.files[0]);
            }
        });

        // Drag and drop
        dropzone.addEventListener('dragover', (e) => {
            e.preventDefault();
            dropzone.classList.add('drag-over');
        });

        dropzone.addEventListener('dragleave', () => {
            dropzone.classList.remove('drag-over');
        });

        dropzone.addEventListener('drop', (e) => {
            e.preventDefault();
            dropzone.classList.remove('drag-over');
            if (e.dataTransfer.files.length > 0) {
                this.handleFileSelect(e.dataTransfer.files[0]);
            }
        });
    }

    /**
     * Open upload modal
     */
    async openUploadModal() {
        const opening = {};
        this.uploadOpening = opening;
        await this.fetchQuota();
        if (this.uploadOpening !== opening) return; // closed while waiting, perhaps in another room
        window.KaziOverlay.open(this.uploadModal);
    }

    /**
     * Close upload modal
     */
    closeUploadModal() {
        this.uploadOpening = null;
        window.KaziOverlay.close(this.uploadModal);
    }

    /**
     * Fetch upload quota
     */
    async fetchQuota() {
        if (!window.currentRoomId) return;
        try {
            const response = await fetch(`/chatbot/api/rooms/${window.currentRoomId}/documents/quota/`, {
                headers: {
                    'X-CSRFToken': getCookie('csrftoken')
                }
            });

            if (response.ok) {
                const data = await response.json();
                this.currentQuota = data;
                this.updateQuotaDisplay(data);
            }
        } catch (error) {
            console.error('Quota fetch error:', error);
        }
    }

    /**
     * Update quota display
     */
    updateQuotaDisplay(quota) {
        const countEl = document.getElementById('quotaCount');
        if (!countEl) return;

        countEl.textContent = `${quota.remaining} / ${quota.total}`;

        // Color coding
        countEl.classList.remove('warning', 'danger');
        if (quota.remaining === 0) {
            countEl.classList.add('danger');
        } else if (quota.remaining <= quota.total * 0.2) {
            countEl.classList.add('warning');
        }
    }

    /**
     * Handle file selection
     */
    async handleFileSelect(file) {
        // Validate file type
        const validTypes = {
            'application/pdf': 'pdf',
            'image/jpeg': 'image',
            'image/jpg': 'image',
            'image/png': 'image',
            'image/gif': 'image',
            'image/webp': 'image'
        };

        if (!validTypes[file.type]) {
            this.showToast('Only PDFs and images are supported', 'error');
            return;
        }

        // Validate file size
        const maxSizes = {
            'pdf': 10 * 1024 * 1024,
            'image': 5 * 1024 * 1024
        };

        const fileType = validTypes[file.type];
        if (file.size > maxSizes[fileType]) {
            const maxMB = maxSizes[fileType] / (1024 * 1024);
            this.showToast(`${fileType.toUpperCase()} files must be under ${maxMB}MB`, 'error');
            return;
        }

        // Show preview
        this.showUploadPreview(file);

        // Upload
        await this.uploadFile(file);
    }

    /**
     * Show upload preview
     */
    showUploadPreview(file) {
        const preview = document.getElementById('uploadPreview');
        const icon = file.type.startsWith('image/') ? 'fa-file-image' : 'fa-file-pdf';
        const sizeKB = (file.size / 1024).toFixed(1);

        preview.textContent = '';
        const item = document.createElement('div');
        item.className = 'upload-preview-item';
        const iconWrap = document.createElement('div');
        iconWrap.className = 'upload-preview-icon';
        const iconEl = document.createElement('i');
        iconEl.className = `fas ${icon}`;
        iconWrap.appendChild(iconEl);
        const info = document.createElement('div');
        info.className = 'upload-preview-info';
        const nameEl = document.createElement('div');
        nameEl.className = 'upload-preview-name';
        nameEl.textContent = file.name;
        const sizeEl = document.createElement('div');
        sizeEl.className = 'upload-preview-size';
        sizeEl.textContent = `${sizeKB} KB`;
        const progress = document.createElement('div');
        progress.className = 'upload-progress';
        const bar = document.createElement('div');
        bar.className = 'upload-progress-bar';
        bar.id = 'uploadProgressBar';
        bar.style.width = '0%';
        progress.appendChild(bar);
        info.appendChild(nameEl);
        info.appendChild(sizeEl);
        info.appendChild(progress);
        item.appendChild(iconWrap);
        item.appendChild(info);
        preview.appendChild(item);
        preview.style.display = 'block';
    }

    /**
     * Upload file
     */
    async uploadFile(file) {
        if (!window.currentRoomId) return;
        const formData = new FormData();
        formData.append('file', file);

        const progressBar = document.getElementById('uploadProgressBar');

        try {
            // Simulate progress
            let progress = 0;
            const progressInterval = setInterval(() => {
                progress += 10;
                if (progressBar) progressBar.style.width = `${Math.min(progress, 90)}%`;
                if (progress >= 90) clearInterval(progressInterval);
            }, 100);

            const response = await fetch(`/chatbot/api/rooms/${window.currentRoomId}/documents/upload/`, {
                method: 'POST',
                headers: {
                    'X-CSRFToken': getCookie('csrftoken')
                },
                body: formData
            });

            clearInterval(progressInterval);
            if (progressBar) progressBar.style.width = '100%';

            const data = await response.json();

            if (response.ok) {
                this.showToast('Document uploaded! Kazi is indexing it now.', 'success');
                setTimeout(() => {
                    this.closeUploadModal();
                }, 1500);

                // Update quota
                await this.fetchQuota();
            } else {
                if (response.status === 429) {
                    this.showToast(`Upload limit reached. Resets in ${data.resets_in_hours} hours.`, 'warning');
                } else {
                    this.showToast(data.error || 'Upload failed', 'error');
                }
            }
        } catch (error) {
            console.error('Upload error:', error);
            this.showToast('Network error. Please try again.', 'error');
        }
    }

    /**
     * Show toast notification
     */
    showToast(message, type = 'success') {
        const toast = document.createElement('div');
        toast.className = `action-toast ${type}`;

        const icons = {
            success: 'fa-check-circle',
            error: 'fa-exclamation-circle',
            warning: 'fa-exclamation-triangle'
        };

        const icon = document.createElement('i');
        icon.className = `fas ${icons[type]}`;
        const messageEl = document.createElement('div');
        messageEl.className = 'action-toast-message';
        messageEl.textContent = message;
        toast.appendChild(icon);
        toast.appendChild(messageEl);

        toast.popover = 'manual'; // over an open dialog, and still there once that closes
        // Above the text box and what waits there: the notice is often about just that.
        const chat = document.getElementById('chat-rooms-container')?.getBoundingClientRect();
        if (chat?.height) toast.style.bottom = `${window.innerHeight - chat.bottom + 12}px`;
        // The same notice again takes the place of the first; another one stands above those still shown.
        const shown = [...document.querySelectorAll('.action-toast')].filter((other) => other.textContent !== message || other.remove());
        if (shown.length) toast.style.bottom = `${window.innerHeight - shown.pop().offsetTop + 8}px`;
        document.body.appendChild(toast);
        toast.showPopover?.();

        setTimeout(() => {
            toast.remove();
        }, 4000);
    }
}

// Initialize on page load
document.addEventListener('DOMContentLoaded', () => {
    window.messageActions = new MessageActions();
});

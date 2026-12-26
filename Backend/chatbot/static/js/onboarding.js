/**
 * Kazi Onboarding Tour
 * Value-driven, user-centric tour for non-tech users.
 * Expanded with Dashboard, Settings, Reminders, and Create Room.
 */

document.addEventListener('DOMContentLoaded', () => {
    const driver = window.driver.js.driver;
    const mentionHint = window.isAiOnlyRoom
        ? 'Just type like you\'re talking to a friend. Ask for advice, a summary, or a joke!'
        : 'Start with @kazi then just type like you\'re talking to a friend, e.g. @kazi how is the weather in Nairobi.';

    const phone = window.matchMedia('(max-width: 767.98px)');

    // On a phone the list of chats covers the conversation, and the tab bar comes with it: each step has the
    // list open when it points into them, and shut when it does not.
    function showPlace(element) {
        const list = window.kaziChatList;
        if (!phone.matches || !list) return;
        list.close();
        if (element && element.closest('.people-list, .app-nav')) list.open({ plain: true });
    }

    // Reminders and Settings are in the tab bar's More.
    const navItem = (key) => (phone.matches ? '.nav-more' : `[data-nav="${key}"]`);

    const tour = () => driver({
        onHighlightStarted: showPlace,
        onDestroyed: () => showPlace(null),
        showProgress: true,
        animate: true,
        allowClose: true,
        overlayColor: 'rgba(0, 0, 0, 0.75)',
        nextBtnText: 'Next →',
        prevBtnText: '← Back',
        doneBtnText: 'Ready to Rock!',
        steps: [
            {
                popover: {
                    title: 'Welcome to Kazi! 👋',
                    description: 'We\'re thrilled to have you here. Kazi is designed to be your "Smarter Sidekick"—helping you stay organized without the technical headaches.',
                    side: "center",
                    align: 'start'
                }
            },
            {
                element: '.people-list',
                popover: {
                    title: 'Your Command Center 🏠',
                    description: 'This is where all your conversations live. Switch between different "Rooms" to keep your projects and chats neatly separated.',
                    side: "right",
                    align: 'start'
                }
            },
            {
                element: '.rooms-head [data-dialog="createRoomModal"]',
                popover: {
                    title: 'Start a New Space ➕',
                    description: 'Need a new area for a project or specialized chat? Just click "+" to create a fresh room in seconds.',
                    side: "right",
                    align: 'center'
                }
            },
            {
                element: '[data-nav="dashboard"]',
                popover: {
                    title: 'The Big Picture 📊',
                    description: 'Jump to your Dashboard anytime for a high-level view of your activity and what needs your attention next.',
                    side: "bottom",
                    align: 'center'
                }
            },
            {
                element: navItem('reminders'),
                popover: {
                    title: 'Never Miss a Beat 🔔',
                    description: 'Set and view your personal reminders. Kazi makes sure you\'re always on top of your schedule.',
                    side: "bottom",
                    align: 'center'
                }
            },
            {
                element: navItem('settings'),
                popover: {
                    title: 'Make it Yours ⚙️',
                    description: 'Adjust your preferences and profile to tailor the Kazi experience exactly how you like it.',
                    side: "bottom",
                    align: 'center'
                }
            },
            {
                element: '#contextPanelToggle',
                popover: {
                    title: 'The "Vault" of Knowledge 🧠',
                    description: 'Kazi remembers important details so you don\'t have to. Open this panel to see what your assistant has saved for you.',
                    side: "left",
                    align: 'start'
                }
            },
            {
                element: '.btn-calendar',
                popover: {
                    title: 'Scheduling Magic ✨',
                    description: 'Click the calendar to sync your schedule. Say goodbye to messy booking emails—Kazi handles it for you.',
                    side: "right",
                    align: 'end'
                }
            },
            {
                element: '#chat-message-input',
                popover: {
                    title: 'Just Say Hi! 💬',
                    description: mentionHint,
                    side: "top",
                    align: 'center'
                }
            },
            {
                popover: {
                    title: 'You\'re All Set! 🎉',
                    description: 'You\'ve got the keys to the castle. Feel free to explore, and remember—Kazi is always here to help. Have fun!',
                    side: "center",
                    align: 'center'
                }
            }
        ]
    });

    let running = null;
    const start = (at = 0) => {
        running = tour();
        running.drive(at);
    };

    // A phone that is turned gets the other navigation: the same step again, pointing into that one.
    phone.addEventListener('change', () => {
        if (!running || !running.isActive()) return;
        const at = running.getActiveIndex();
        running.destroy();
        setTimeout(() => start(at)); // the list of chats shuts at the same news, so after it
    });

    // Handle "Take Tour" button click
    const startTourBtn = document.getElementById('startTour');
    if (startTourBtn) {
        startTourBtn.addEventListener('click', (e) => {
            e.preventDefault();
            start();
        });
    }

    // Auto-start for first-time users
    if (!localStorage.getItem('kazi_tour_seen')) {
        setTimeout(() => {
            start();
            localStorage.setItem('kazi_tour_seen', 'true');
        }, 1500);
    }
});

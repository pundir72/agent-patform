/* ── Hireagent Theme Toggle (Tailwind dark: class mode) ── */
(function() {
    'use strict';

    const STORAGE_KEY = 'hireagent_theme';
    const SUN_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="width:20px;height:20px"><circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg>';
    const MOON_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="width:20px;height:20px"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';

    function getPreferred() {
        const stored = localStorage.getItem(STORAGE_KEY);
        if (stored === 'dark' || stored === 'light') return stored;
        return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    }

    function applyTheme(theme, animate) {
        const html = document.documentElement;
        if (animate) {
            html.style.transition = 'background-color 0.3s ease, color 0.3s ease';
            setTimeout(() => { html.style.transition = ''; }, 350);
        }
        if (theme === 'dark') {
            html.classList.add('dark');
        } else {
            html.classList.remove('dark');
        }
        html.setAttribute('data-theme', theme);
        localStorage.setItem(STORAGE_KEY, theme);
        updateToggleIcon(theme);
        window.dispatchEvent(new CustomEvent('themechange', { detail: { theme } }));
    }

    function updateToggleIcon(theme) {
        const btn = document.querySelector('.theme-toggle-btn');
        if (btn) btn.innerHTML = theme === 'dark' ? SUN_SVG : MOON_SVG;
    }

    function createToggle() {
        if (document.querySelector('.theme-toggle-btn')) return;
        const btn = document.createElement('button');
        btn.className = 'theme-toggle-btn';
        btn.setAttribute('aria-label', 'Toggle theme');
        btn.setAttribute('title', 'Toggle light/dark mode');
        Object.assign(btn.style, {
            position: 'fixed',
            top: '18px',
            right: '20px',
            zIndex: '9999',
            width: '40px',
            height: '40px',
            borderRadius: '12px',
            border: '1px solid',
            borderColor: 'rgba(128,128,128,0.2)',
            background: 'rgba(255,255,255,0.8)',
            backdropFilter: 'blur(8px)',
            color: '#6b7280',
            cursor: 'pointer',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            transition: 'all 0.2s ease',
            boxShadow: '0 2px 8px rgba(0,0,0,0.08)',
        });
        btn.addEventListener('mouseenter', () => {
            btn.style.borderColor = '#6366f1';
            btn.style.color = '#6366f1';
            btn.style.transform = 'scale(1.05)';
        });
        btn.addEventListener('mouseleave', () => {
            btn.style.borderColor = 'rgba(128,128,128,0.2)';
            btn.style.color = '#6b7280';
            btn.style.transform = 'scale(1)';
        });
        btn.addEventListener('click', () => {
            const isDark = document.documentElement.classList.contains('dark');
            applyTheme(isDark ? 'light' : 'dark', true);
            // Update button bg for dark mode
            btn.style.background = document.documentElement.classList.contains('dark')
                ? 'rgba(30,30,50,0.8)' : 'rgba(255,255,255,0.8)';
        });
        document.body.appendChild(btn);
        // Set initial bg
        const isDark = document.documentElement.classList.contains('dark');
        btn.style.background = isDark ? 'rgba(30,30,50,0.8)' : 'rgba(255,255,255,0.8)';
    }

    // Apply theme immediately to prevent flash
    applyTheme(getPreferred(), false);

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', createToggle);
    } else {
        createToggle();
    }
})();

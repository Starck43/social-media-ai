/* The editor may be inserted or replaced while a source dialog is open. */
document.addEventListener('click', event => {
    const button = event.target.closest('.source-metrics button[aria-controls]');
    if (!button) return;
    const stats = button.closest('.source-stats');
    const expand = button.getAttribute('aria-expanded') !== 'true';
    for (const item of stats.querySelectorAll('button[aria-controls]')) {
        const opened = expand && item === button;
        item.setAttribute('aria-expanded', String(opened));
        stats.querySelector('#' + item.getAttribute('aria-controls')).hidden = !opened;
    }
});

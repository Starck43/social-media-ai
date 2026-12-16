/* The editor may be inserted or replaced while a source dialog is open. */
document.addEventListener('click', event => {
    const button = event.target.closest('.source-metrics button[aria-controls]');
    if (!button) return;
    const stats = button.closest('.source-stats');
    const height = stats.getBoundingClientRect().height;
    stats.getAnimations().forEach(animation => animation.cancel());
    const expand = button.getAttribute('aria-expanded') !== 'true';
    for (const item of stats.querySelectorAll('button[aria-controls]')) {
        const opened = expand && item === button;
        item.setAttribute('aria-expanded', String(opened));
        stats.querySelector('#' + item.getAttribute('aria-controls')).hidden = !opened;
    }
    if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    const next = stats.getBoundingClientRect().height;
    if (next !== height) {
        stats.animate([{ height: height + 'px' }, { height: next + 'px' }], { duration: 200, easing: 'ease-out' });
    }
    if (expand) stats.querySelector('.source-breakdown:not([hidden])').animate(
        [{ opacity: 0, transform: 'translateY(-4px)' }, { opacity: 1, transform: 'none' }],
        { duration: 180, easing: 'ease-out' },
    );
});

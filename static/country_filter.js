(() => {
    for (const root of document.querySelectorAll('[data-country-filter]')) {
        const input = root.querySelector('input');
        const toggle = root.querySelector('button');
        const menu = root.querySelector('.dropdown-menu');
        const list = menu.querySelector('[role=listbox]');
        const empty = menu.querySelector('[role=status]');
        const countries = JSON.parse(root.querySelector('script').textContent);
        let active = -1;
        let results = [];

        function close() {
            menu.classList.remove('show');
            input.setAttribute('aria-expanded', 'false');
            input.removeAttribute('aria-activedescendant');
        }

        function choose(name) {
            input.value = name;
            input.focus();
            close();
            input.dispatchEvent(new Event('change', {bubbles: true}));
        }

        function render(query) {
            const words = query.normalize('NFKC').toLowerCase().trim().split(/\s+/).filter(Boolean);
            const matches = countries.filter(country => words.every(word => country.keywords.includes(word)));
            results = words.length ? matches : [{name: ''}, ...matches];
            list.replaceChildren();
            active = -1;
            input.removeAttribute('aria-activedescendant');
            results.forEach(({name, english}, index) => {
                const option = document.createElement('button');
                option.type = 'button';
                option.tabIndex = -1;
                option.id = `${list.id}-${index}`;
                option.className = 'dropdown-item py-1 text-wrap';
                option.setAttribute('role', 'option');
                option.setAttribute('aria-selected', String(name === input.value));
                option.textContent = name || '— 全部 —';
                if (english && english !== name) {
                    const subtitle = document.createElement('small');
                    subtitle.className = 'd-block text-body-secondary';
                    subtitle.textContent = english;
                    option.append(subtitle);
                }
                option.addEventListener('click', () => choose(name));
                list.append(option);
            });
            empty.hidden = results.length > 0;
            menu.scrollTop = 0;
            menu.classList.add('show');
            input.setAttribute('aria-expanded', 'true');
        }

        function open() {
            render(countries.some(country => country.name === input.value) ? '' : input.value);
        }

        toggle.hidden = false;
        toggle.addEventListener('mousedown', event => event.preventDefault());
        toggle.addEventListener('click', () => {
            const expanded = menu.classList.contains('show');
            input.focus();
            if (expanded) close();
            else render('');
        });
        menu.addEventListener('mousedown', event => event.preventDefault());
        root.addEventListener('focusout', event => {
            if (!root.contains(event.relatedTarget)) close();
        });
        input.addEventListener('focus', open);
        input.addEventListener('click', () => {
            if (!menu.classList.contains('show')) open();
        });
        input.addEventListener('input', () => render(input.value));
        input.addEventListener('keydown', event => {
            if (event.isComposing || event.keyCode === 229) return;
            if (event.key === 'Escape' && menu.classList.contains('show')) {
                event.preventDefault();
                close();
            } else if (event.key === 'Enter' && menu.classList.contains('show') && active >= 0) {
                event.preventDefault();
                choose(results[active].name);
            } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
                event.preventDefault();
                if (!menu.classList.contains('show')) open();
                if (!results.length) return;
                const next = event.key === 'ArrowDown' ? active + 1 : active < 0 ? results.length - 1 : active - 1;
                active = Math.max(0, Math.min(next, results.length - 1));
                Array.from(list.children).forEach((option, index) => option.classList.toggle('active', active === index));
                const option = list.children[active];
                input.setAttribute('aria-activedescendant', option.id);
                option.scrollIntoView({block: 'nearest'});
            }
        });
    }
})();

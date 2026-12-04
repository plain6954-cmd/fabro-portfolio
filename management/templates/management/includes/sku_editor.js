if (editor) {
    const {slots, options} = JSON.parse(document.getElementById('sku-catalogs').textContent);
    options.primary_colour = options.secondary_colour.filter(item => item.code !== '00');
    const fields = [...slots, 'region'];
    const description = editor.elements.description;
    const preview = editor.querySelector('output');
    const save = editor.querySelector('[type=submit]');
    const restore = editor.querySelector('[data-restore]');
    const error = editor.querySelector('[role=alert]');
    const csv = document.getElementById('btnToggleCsvUpload');
    let draft, original, values, manual, saving;

    function refresh() {
        const [v,m,e,s,a,b,y,r,n,q] = slots.map((slot, i) =>
            values[slot]?.code ?? ['XX','X','X','X','XX','XX','XX','X','X','X'][i]);
        preview.value = [v, m+e+s, a+b, y+r+n+q].join('-');
        draft.cells[1].textContent = preview.value;
        if (!manual) description.value = slots.filter(key => values[key]).map(key => values[key].name).join(' · ');
        editor.querySelector('[data-mode]').textContent = t(manual ? 'Manual' : 'Automatic');
        restore.disabled = !manual;
        const count = fields.filter(key => values[key]).length;
        editor.querySelector('[data-progress]').textContent = count + ' / ' + fields.length;
        error.textContent = !options.region.length ? t('Add a Region in Master Settings before saving.')
            : description.value.length > 255 ? t('Shorten the description to 255 characters.') : '';
        save.disabled = saving || count < fields.length || !!error.textContent;
    }

    // Each list stays in the native popover top layer. Typing filters options
    // without changing the selection until a specific identity is committed.
    function picker(slot, index) {
        const cell = draft.insertCell();
        const heading = table.tHead.rows[0].cells[index + 2];
        const label = heading.dataset.label || heading.textContent.trim();
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'sku-choice';
        button.dataset.slot = slot;
        const panel = document.createElement('div');
        panel.className = 'sku-choices';
        panel.id = 'sku-picker-' + slot;
        panel.setAttribute('popover', 'auto');
        button.setAttribute('popovertarget', panel.id);
        const query = document.createElement('input');
        query.type = 'text';
        query.autofocus = true;
        query.autocomplete = 'off';
        query.placeholder = slot === 'region' ? t('Search regions') : t('Search name or code');
        query.setAttribute('aria-label', t('Search') + ' · ' + label);
        query.setAttribute('role', 'combobox');
        query.setAttribute('aria-autocomplete', 'list');
        query.setAttribute('aria-expanded', 'true');
        const list = document.createElement('div');
        list.id = panel.id + '-list';
        list.setAttribute('role', 'listbox');
        list.setAttribute('aria-label', label);
        query.setAttribute('aria-controls', list.id);
        panel.append(query, list);
        cell.append(button, panel);

        const entries = [...options[slot]];
        if (original) {
            const prev = original.cells[index + 2];
            const prior = {id: Number(prev.dataset.id), name: prev.textContent, code: prev.dataset.code, kind: prev.dataset.kind};
            const active = entries.find(item => item.id === prior.id);
            if (!active && slot !== 'region') entries.push(prior); // Unchanged retired selection only.
            values[slot] = active || (slot === 'region' ? null : prior);
        }
        function display() {
            button.textContent = values[slot]?.name ?? t('Select');
            button.toggleAttribute('data-empty', !values[slot]);
            button.title = label + ' · ' + button.textContent;
            button.setAttribute('aria-label', button.title);
        }
        display();
        let current;
        function highlight(option) {
            current?.classList.remove('current');
            current = option;
            if (option) {
                option.classList.add('current');
                query.setAttribute('aria-activedescendant', option.id);
                option.scrollIntoView({block: 'nearest', inline: 'nearest'});
            } else query.removeAttribute('aria-activedescendant');
        }
        function render() {
            const needle = query.value.trim().toLowerCase();
            const matches = entries.filter(item => {
                if (slot === 'vehicle' && item.code === 'UN' && values.model_start?.kind === 'year') return false;
                if (slot === 'model_start' && values.vehicle?.code === 'UN' && item.kind !== 'universal') return false;
                return item.name.toLowerCase().includes(needle) || item.code?.toLowerCase().includes(needle);
            });
            list.replaceChildren();
            let preferred;
            for (const item of matches) {
                const option = document.createElement('div');
                option.id = list.id + '-' + item.id;
                option.setAttribute('role', 'option');
                option.setAttribute('aria-selected', String(item === values[slot]));
                if (item.code) {
                    const code = document.createElement('b');
                    code.textContent = item.code;
                    option.append(code);
                }
                option.append(item.name);
                if (needle ? item.code?.toLowerCase() === needle : item === values[slot]) preferred = option;
                option.onclick = () => {
                    values[slot] = item;
                    panel.hidePopover();
                    display();
                    refresh();
                    button.focus();
                    button.scrollIntoView({block: 'nearest', inline: 'nearest'});
                };
                list.append(option);
            }
            if (!matches.length) list.textContent = t('No matches');
            // Token 00 alone cannot identify a model start. Require an
            // explicit name, click or arrow-key selection in this case.
            const ambiguous = slot === 'model_start' && needle === '00';
            highlight(ambiguous ? null : preferred || list.firstElementChild);
            positionPopover();
        }
        panel.onbeforetoggle = event => {
            if (event.newState !== 'open') return;
            query.value = '';
            render();
            requestAnimationFrame(() => {
                if (panel.matches(':popover-open')) highlight(current);
            });
        };
        query.oninput = render;
        query.onkeydown = event => {
            if (event.isComposing) return;
            if (event.key === 'Enter') {
                event.preventDefault();
                current?.click();
            } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
                event.preventDefault();
                highlight(event.key === 'ArrowDown' ? current?.nextElementSibling || list.firstElementChild
                    : current?.previousElementSibling || list.lastElementChild);
            } else if (event.key === 'Tab') {
                panel.hidePopover();
                button.focus();
            }
        };
        button.onkeydown = event => {
            if (event.key === 'ArrowDown') { event.preventDefault(); button.click(); }
        };
    }

    function openEditor(row = null) {
        if (draft) return;
        original = row;
        select();
        toggleCsvExpand(false);
        table.querySelector(':popover-open')?.hidePopover();
        table.tHead.inert = true;
        if (add) {
            add.disabled = csv.disabled = true;
            add.setAttribute('aria-expanded', String(!row));
        }
        values = {};
        manual = row?.dataset.mode === 'manual';
        saving = false;
        description.value = row?.dataset.description ?? '';
        editor.querySelector('[data-heading]').textContent = t(row ? 'Edit SKU' : 'New SKU');
        editor.hidden = false;
        draft = document.createElement('tr');
        draft.id = 'sku-draft';
        const number = draft.insertCell();
        number.className = 'sku-col-num';
        number.textContent = row?.cells[0].textContent ?? '+';
        draft.insertCell().className = 'sku-col-code';
        fields.forEach(picker);
        const pencil = document.createElement('button');
        pencil.type = 'button';
        pencil.title = t('Edit description');
        pencil.setAttribute('aria-label', pencil.title);
        pencil.innerHTML = '<i class="fas fa-pen" aria-hidden="true"></i>';
        pencil.onclick = () => description.focus();
        draft.insertCell().append(pencil);
        if (row) {
            row.hidden = true;
            row.before(draft);
        } else {
            body.prepend(draft);
            const empty = body.querySelector('.sku-empty');
            if (empty) empty.closest('tr').hidden = true;
        }
        refresh();
        table.parentElement.scrollLeft = 0;
        draft.querySelector('button').focus();
    }

    function closeEditor(focus) {
        if (!draft) return;
        draft.remove();
        draft = null;
        editor.hidden = true;
        editor.inert = table.tHead.inert = false;
        if (original) original.hidden = false;
        const empty = body.querySelector('.sku-empty');
        if (empty) empty.closest('tr').hidden = false;
        if (add) {
            add.disabled = csv.disabled = false;
            add.setAttribute('aria-expanded', 'false');
        }
        if (focus) (original || add).focus();
    }

    add?.addEventListener('click', () => openEditor());
    edit?.addEventListener('click', event => {
        if (!selected?.dataset.revision) return;
        event.preventDefault();
        event.stopPropagation();
        openEditor(selected);
    });
    editor.querySelector('[data-cancel]').onclick = () => closeEditor(true);
    pageScope.listen(document, 'htmx:beforeHistorySave', () => closeEditor(false));
    description.oninput = () => { manual = true; refresh(); };
    restore.onclick = () => { manual = false; refresh(); description.focus(); };

    editor.onsubmit = async event => {
        event.preventDefault();
        if (!draft || saving || save.disabled) return;
        const data = new FormData(editor);
        data.set('structured_sku', '1');
        data.set('description_mode', manual ? 'manual' : 'auto');
        data.set('code', preview.value);
        fields.forEach(slot => data.set(slot, values[slot].id));
        if (original) data.set('revision', original.dataset.revision);
        const pending = draft;
        saving = editor.inert = draft.inert = save.disabled = true;
        try {
            const response = await fetch(original?.dataset.editUrl || editor.dataset.createUrl,
                {method: 'POST', body: data, mode: 'same-origin', redirect: 'error'});
            if (!editor.isConnected || pending !== draft) return;
            if (response.status === 403) throw new Error(t('Permission denied. Refresh and check your access.'));
            if (response.status === 404) throw new Error(t('This SKU no longer exists.'));
            const result = await response.json();
            if (!response.ok || !result.id) throw new Error(result.error || t('Could not save SKU.'));
            location.replace(location.pathname + location.search);
        } catch (failure) {
            if (pending !== draft) return;
            saving = editor.inert = draft.inert = false;
            refresh();
            error.textContent = failure instanceof TypeError || failure instanceof SyntaxError
                ? t('Save could not be confirmed. Check the catalog before retrying.') : failure.message;
        }
    };
}

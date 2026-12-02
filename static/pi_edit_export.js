(() => {
    function setupExportPrompts() {
        const form = document.getElementById('pi-form');
        const exportLink = document.getElementById('piExportLink');
        const unsavedDialog = document.getElementById('piUnsavedExport');
        const savedDialog = document.getElementById('piSavedExport');
        const promptField = form.elements.namedItem('prompt_after_save');
        const ignoredFields = new Set(['csrf_token', 'version', 'prompt_after_save', 'total_amount',
            'downstream_unlock', 'downstream_change_reason']);

        function orderInputs() {
            const values = [];
            for (const field of form.elements) {
                if (!field.name || ignoredFields.has(field.name) || field.tagName === 'BUTTON') continue;
                let value = field.value;
                if (field.type === 'file') value = Array.from(field.files, file => [file.name, file.size, file.lastModified]);
                if (field.type === 'checkbox' || field.type === 'radio') value = field.checked ? field.value : null;
                // The historical contact is selected asynchronously on page load.
                if (field.name === 'contact_id' && !value) value = field.dataset.selected;
                values.push([field.name, value]);
            }
            return JSON.stringify(values);
        }

        const initialInputs = orderInputs();
        function confirmSavedExport(event) {
            if (event.type === 'auxclick' && event.button !== 1) return;
            if (orderInputs() === initialInputs) return;
            event.preventDefault();
            bootstrap.Modal.getOrCreateInstance(unsavedDialog).show();
        }

        exportLink.addEventListener('click', confirmSavedExport);
        exportLink.addEventListener('auxclick', confirmSavedExport);
        document.getElementById('piSaveBeforeExport').addEventListener('click', () => {
            unsavedDialog.addEventListener('hidden.bs.modal', () => form.requestSubmit(), { once: true });
            bootstrap.Modal.getInstance(unsavedDialog).hide();
        });
        form.addEventListener('submit', event => {
            promptField.value = !event.defaultPrevented && orderInputs() !== initialInputs ? '1' : '0';
        });

        const url = new URL(window.location.href);
        if (url.searchParams.has('saved_version')) {
            url.searchParams.delete('saved_version');
            history.replaceState(history.state, '', url);
        }
        if (savedDialog) {
            const modal = bootstrap.Modal.getOrCreateInstance(savedDialog);
            document.getElementById('piExportSavedVersion').addEventListener('click', () => modal.hide());
            modal.show();
        }
    }

    document.addEventListener('DOMContentLoaded', () => setTimeout(setupExportPrompts, 0));
})();

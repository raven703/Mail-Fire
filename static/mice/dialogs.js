(() => {
  document.addEventListener('click', event => {
    const helpTrigger = event.target.closest('[data-page-help]');
    if (helpTrigger) {
      const dialog = document.getElementById(helpTrigger.dataset.pageHelp);
      if (dialog && !dialog.open) {
        dialog.addEventListener('close', () => {
          if (helpTrigger.isConnected) helpTrigger.focus();
        }, {once: true});
        dialog.showModal();
      }
      return;
    }
    if (event.target.closest('[data-category-help]')) {
      document.querySelector('[data-category-help-dialog]').showModal();
    }
    if (event.target.closest('[data-help-close]')) {
      event.target.closest('dialog').close();
    }
  });
  // Use the common editor layout, rather than a browser-native alert/confirm.
  function editorNotice(title, message, confirm = false, labels = null) {
    return new Promise(resolve => {
      const dialog = document.createElement('dialog');
      dialog.className = 'editor-dialog';
      dialog.dataset.editorNotice = '';
      const layout = document.createElement('div');
      layout.className = 'editor-dialog-layout';
      const header = document.createElement('header');
      header.className = 'editor-dialog-header';
      const heading = document.createElement('h2');
      heading.textContent = title;
      heading.id = 'mice-editor-notice-title';
      dialog.setAttribute('aria-labelledby', heading.id);
      header.append(heading);
      const body = document.createElement('div');
      body.className = 'editor-dialog-body';
      if (!confirm) body.setAttribute('role', 'alert');
      for (const line of message.split('\n').filter(Boolean)) {
        const p = document.createElement('p');
        p.textContent = line;
        body.append(p);
      }
      const footer = document.createElement('footer');
      footer.className = 'editor-dialog-footer';
      const button = (label, accepted, primary = false) => {
        const node = document.createElement('button');
        node.type = 'button';
        node.textContent = label;
        if (primary) node.className = 'primary';
        node.addEventListener('click', () => dialog.close(accepted ? 'yes' : 'no'));
        footer.append(node);
        return node;
      };
      if (confirm) button(labels?.accept || 'Закрыть без сохранения', true);
      const safe = button(confirm ? (labels?.cancel || 'Продолжить редактирование') : 'Понятно', false, true);
      layout.append(header, body, footer);
      dialog.append(layout);
      document.body.append(dialog);
      dialog.addEventListener('close', () => {
        const accepted = dialog.returnValue === 'yes';
        dialog.remove();
        resolve(accepted);
      }, {once: true});
      dialog.showModal();
      safe.focus();
    });
  }
  document.addEventListener('click', async event => {
    const button = event.target.closest('[data-delete-exclusion]');
    if (!button) return;
    event.preventDefault();
    const accepted = await editorNotice('Удаление исключения',
      'Удалить исключение «' + button.dataset.deleteExclusion + '»?', true,
      {accept: 'Удалить', cancel: 'Отмена'});
    if (accepted && button.isConnected) button.form.requestSubmit(button);
  });

  const pendingApproval = new WeakSet();
  const confirmedApproval = new WeakSet();
  const submittedApproval = new WeakSet();
  document.addEventListener('submit', async event => {
    const form = event.target, button = event.submitter;
    if (form.id !== 'approve-examples' || button?.name === 'scope') return;
    if (confirmedApproval.has(form)) {
      submittedApproval.add(form);
      return;
    }
    event.preventDefault();
    event.stopImmediatePropagation();
    if (!button?.dataset.confirm || pendingApproval.has(form) || submittedApproval.has(form)) return;
    pendingApproval.add(form);
    try {
      const ok = await editorNotice('Подтверждение действия', button.dataset.confirm, true,
        {accept: button.textContent.trim(), cancel: 'Отмена'});
      if (ok && form.isConnected && !button.disabled) {
        confirmedApproval.add(form);
        form.requestSubmit(button);
      }
    } finally {
      confirmedApproval.delete(form);
      pendingApproval.delete(form);
    }
  }, true);
  const pendingDelete = new WeakSet();
  const submittedDelete = new WeakSet();
  document.addEventListener('htmx:confirm', async event => {
    const {question, elt, issueRequest} = event.detail;
    if (!question || !elt.closest('[data-example-delete]')) return;
    event.preventDefault();
    const form = elt.closest('[data-example-delete]');
    if (pendingDelete.has(form) || submittedDelete.has(form)) return;
    pendingDelete.add(form);
    try {
      if (await editorNotice('Удаление примера', question, true, {accept:'Удалить', cancel:'Отмена'})
          && elt.isConnected) {
        submittedDelete.add(form);
        issueRequest(true);
      }
    } finally { pendingDelete.delete(form); }
  });
  document.addEventListener('htmx:afterRequest', event => {
    if (event.detail.successful) return;
    const form = event.detail.elt.closest('[data-example-delete]');
    if (form) submittedDelete.delete(form);
  });
  window.addEventListener('pageshow', () => {
    document.querySelectorAll('#approve-examples').forEach(form => submittedApproval.delete(form));
  });

  function categoryDraft(dialog) {
    if (!dialog.hasAttribute('data-category-save-editor')) return null;
    const form = dialog.querySelector('form.editor-dialog-layout');
    const status = dialog.querySelector('[data-category-save-status]');
    if (!form) return null;
    const savedMessage = status?.textContent.trim() || '';
    const invalidDraft = dialog.hasAttribute('data-unsaved-response');
    const snapshot = () => JSON.stringify([...new FormData(form)].filter(([name]) =>
      !['csrfmiddlewaretoken', 'keep_editor', 'editor_tab'].includes(name)));
    // Rule, group and risk widgets normalize their controls during the same
    // DOMContentLoaded/HTMX initialization. Compare against that ready state.
    let baseline = null;
    let scheduled = false;
    const dirty = () => invalidDraft || (baseline !== null && snapshot() !== baseline);
    const refresh = () => {
      if (!status || !dialog.isConnected || dialog.dataset.busy === 'true') return;
      status.textContent = invalidDraft ? 'Не сохранено: исправьте ошибки' : dirty() ? 'Есть несохранённые изменения' : savedMessage;
    };
    setTimeout(() => {
      if (!dialog.isConnected) return;
      baseline = snapshot();
      refresh();
    }, 0);
    const schedule = () => {
      if (scheduled) return;
      scheduled = true;
      setTimeout(() => { scheduled = false; refresh(); }, 0);
    };
    // A snapshot includes dynamically added/deleted forms, risk fields and
    // serialized group assignments (including drag/drop), not just text inputs.
    ['input', 'change', 'click', 'drop'].forEach(event => form.addEventListener(event, schedule));
    form.addEventListener('submit', event => {
      if (dialog.dataset.busy !== 'true') return;
      event.preventDefault();
      event.stopImmediatePropagation();
    }, true);
    return {dirty, status};
  }

  function initialize() {
    document.querySelectorAll('dialog[data-editor]').forEach(dialog => {
      if (dialog.open) return;
      const previous = document.activeElement;
      const overflow = document.body.style.overflow;
      document.body.style.overflow = 'hidden';
      const draft = categoryDraft(dialog);
      let trialFilePickerOpen = false;
      dialog.querySelectorAll('input[type="file"][data-trial-picker]').forEach(input => {
        input.addEventListener('click', () => { trialFilePickerOpen = true; });
        ['change', 'cancel'].forEach(name => input.addEventListener(name, () => {
          trialFilePickerOpen = false;
        }));
      });
      let closing = false;
      const close = async () => {
        if (dialog.dataset.busy === 'true' || closing) return;
        closing = true;
        if (draft?.dirty() && !await editorNotice('Несохранённые изменения',
          'Есть несохранённые изменения. Закрыть редактор без сохранения?', true)) {
          closing = false;
          return;
        }
        dialog.close();
        document.body.style.overflow = overflow;
        if (previous && previous.focus) previous.focus();
        if (dialog.dataset.closeUrl) window.location.assign(dialog.dataset.closeUrl);
      };
      dialog.addEventListener('cancel', event => {
        // Native file inputs emit a bubbling cancel event when selection is
        // dismissed. Only cancellation of the dialog itself may close it.
        if (event.target !== dialog) return;
        event.preventDefault();
        event.stopPropagation();
        // A picker cancellation must not close the editor. Once the picker
        // returns, Escape closes normally, even while its input retains focus.
        if (trialFilePickerOpen) {
          trialFilePickerOpen = false;
          return;
        }
        close();
      });
      dialog.querySelectorAll('[data-dialog-close]').forEach(button => {
        button.addEventListener('click', close);
      });
      dialog.querySelectorAll('form.editor-dialog-layout').forEach(form => {
        let confirmed = null, pending = false;
        form.addEventListener('submit', async event => {
          const submitter = event.submitter;
          const confirmation = submitter?.dataset.confirm;
          if (pending) { event.preventDefault(); return; }
          if (confirmation && confirmed !== submitter) {
            event.preventDefault();
            pending = true;
            try {
              const accepted = await editorNotice('Подтверждение действия', confirmation, true,
                {accept: submitter.dataset.confirmLabel || 'Подтвердить', cancel: 'Отмена'});
              if (accepted && dialog.open && form.isConnected) {
                pending = false;
                confirmed = submitter;
                form.requestSubmit(submitter);
              }
            } finally {
              pending = false;
              confirmed = null;
            }
            return;
          }
          if (event.submitter && (event.submitter.value.startsWith('edit_category:') || ['start_category', 'create_category', 'edit_category', 'save_category', 'cancel_category'].includes(event.submitter.value))) return;
          dialog.dataset.busy = 'true';
          if (draft?.status) draft.status.textContent = 'Сохранение…';
          // Preserve submitter name/value: disabling it here would omit the action.
          dialog.querySelectorAll('[data-dialog-close]').forEach(button => button.disabled = true);
        });
      });
      dialog.showModal();
      const input = dialog.querySelector('input:not([type="hidden"]):not(:disabled)');
      if (input) input.focus();
      const summary = dialog.querySelector('[data-category-validation-summary]');
      if (summary) {
        const error = [...dialog.querySelectorAll('.errorlist')].find(node =>
          !summary.contains(node) && node !== summary && !node.closest('[data-deleted]'));
        if (error) {
          for (let parent = error.parentElement; parent && parent !== dialog; parent = parent.parentElement) {
            if (parent.tagName === 'DETAILS') parent.open = true;
          }
          const panel = error.closest('[role="tabpanel"]');
          if (panel) dialog.querySelector('[data-tab="' + panel.id + '"]')?.click();
          error.closest('.ui-field, label')?.querySelector('input, select, textarea')?.focus();
        }
        const message = [...summary.querySelectorAll('p')].map(p => p.textContent.trim()).join('\n');
        editorNotice('Не удалось сохранить', message);
      }
    });
  }
  document.addEventListener('DOMContentLoaded', initialize);
  document.addEventListener('htmx:afterSettle', initialize);
})();
(() => {
  function dispose(root) {
    root.querySelectorAll('[data-document-viewer]').forEach(form => form.dispatchEvent(new Event('mice:dispose')));
  }

  document.addEventListener('htmx:afterSwap', event => {
    const dialog = event.detail.target;
    if (dialog.id !== 'attachment-viewer-host' || !dialog.querySelector('#attachment-viewer')) return;
    const trigger = event.detail.requestConfig.elt;
    const overflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    dialog.addEventListener('close', () => {
      dispose(dialog);
      dialog.replaceChildren();
      document.body.style.overflow = overflow;
      if (trigger && trigger.isConnected) trigger.focus();
    }, {once: true});
    dialog.querySelectorAll('[data-viewer-close]').forEach(button => {
      button.addEventListener('click', () => dialog.close());
    });
    dialog.showModal();
  });

  document.addEventListener('htmx:beforeCleanupElement', event => {
    const root = event.detail.elt;
    if (root.matches && root.matches('[data-document-viewer]')) root.dispatchEvent(new Event('mice:dispose'));
    if (root.querySelectorAll) dispose(root);
    if (root.matches && root.matches('#attachment-viewer-host[open]')) root.close();
  });
})();

(() => {
  let trigger;
  document.addEventListener('htmx:beforeRequest', event => {
    if (event.detail.elt.hasAttribute('data-picker-create')) trigger = event.detail.elt;
  });
  document.addEventListener('htmx:afterSwap', event => {
    const slot = event.detail.target;
    if (slot.id !== 'picker-create-slot') return;
    const dialog = slot.querySelector('[data-picker-create-dialog]');
    if (!dialog) return;
    const close = () => dialog.close();
    dialog.querySelectorAll('[data-picker-create-close]').forEach(button => button.addEventListener('click', close));
    dialog.addEventListener('close', () => {
      dialog.remove();
      if (trigger && trigger.isConnected) trigger.focus();
    }, {once: true});
    dialog.showModal();
  });
  document.addEventListener('mice:category-created', event => {
    if (!trigger || !trigger.isConnected) return;
    const picker = trigger.form.querySelector('[data-category-picker]');
    const dialog = document.querySelector('[data-picker-create-dialog]');
    if (picker) picker.dispatchEvent(new CustomEvent('mice:add-picker-option', {detail: event.detail}));
    if (dialog) dialog.close();
  });
})();

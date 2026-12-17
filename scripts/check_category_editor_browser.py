"""Write regression against the disposable server in test_category_editor_browser.

Run with the existing Playwright environment; never point this at production.
"""
import json
import os
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def main():
    base = os.environ.get('MICE_EDITOR_TEST_URL', 'http://127.0.0.1:18089')
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(base + '/login/')
        page.locator('[name=username]').fill('editor-browser')
        page.locator('[name=password]').fill('editor-browser-test-password')
        page.get_by_role('button', name='Войти', exact=True).click()
        page.wait_for_url('**/overview/')
        results = []
        for count in (9, 10, 12):
            url = f'{base}/categories/RU4-browser-{count}/?edit=1'
            for mode in ('all', 'any', 'priority'):
                page.goto(url)
                dialog = page.locator('dialog[open]')
                match = dialog.locator('[name=match_mode]')
                match.select_option(mode)
                priority = dialog.locator('[data-priority-fields]')
                if mode == 'priority':
                    expect(priority).to_be_visible()
                    for name, index in (('leader', 1), ('supporter', 2)):
                        dialog.locator(f'[name={name}]').select_option(index=index)
                    for name, value in (('upper', '.91'), ('lower', '.42'), ('support_threshold', '.63')):
                        dialog.locator(f'[name={name}]').fill(value)
                else:
                    expect(priority).not_to_be_visible()
                dialog.get_by_role('tab', name='Правила').click()
                rules = dialog.locator('.category-rule-form')
                expect(rules).to_have_count(count)
                toggle = rules.last.locator('[data-toggle-rule]')
                toggle.click()
                expect(toggle).to_have_attribute('aria-checked', 'false')
                expect(rules.last.locator('[data-rule-status]')).to_have_text('Выключено')
                expect(dialog.locator('[data-active-rule-count]')).to_have_text(f'Активных: {count-1} из {count}')
                dialog.get_by_role('button', name='Сохранить', exact=True).click()
                expect(page.locator('dialog.category-description-dialog[open]')).to_be_visible()
                page.goto(url)
                dialog = page.locator('dialog[open]')
                expect(dialog.locator('[name=match_mode]')).to_have_value(mode)
                if mode == 'priority':
                    expect(dialog.locator('[name=upper]')).to_have_value('0.91')
                    expect(dialog.locator('[name=lower]')).to_have_value('0.42')
                    expect(dialog.locator('[name=support_threshold]')).to_have_value('0.63')
                dialog.get_by_role('tab', name='Правила').click()
                last = dialog.locator('.category-rule-form').last
                expect(last.locator('[name$="-enabled"]')).not_to_be_checked()
                last.locator('[data-toggle-rule]').click()
                expect(last.locator('[name$="-enabled"]')).to_be_checked()
                dialog.get_by_role('button', name='Сохранить', exact=True).click()
                expect(page.locator('dialog.category-description-dialog[open]')).to_be_visible()
                results.append((count, mode))
            page.goto(url)
            # Server-side cross-field error must replace the dialog, not vanish.
            dialog = page.locator('dialog[open]')
            dialog.locator('[name=lower]').fill('.99')
            dialog.get_by_role('button', name='Сохранить', exact=True).click()
            expect(page.get_by_role('dialog', name='Не удалось сохранить')).to_contain_text('Изменения не сохранены')
            expect(page.get_by_role('dialog', name='Не удалось сохранить')).to_contain_text('Lower threshold')
            page.get_by_role('dialog', name='Не удалось сохранить').get_by_role('button', name='Понятно').click()
            page.locator('dialog[open] [data-dialog-close]').first.click()
            page.get_by_role('dialog', name='Несохранённые изменения').get_by_role('button', name='Закрыть без сохранения').click()
            page.wait_for_url('**/categories/')
        assert not errors, errors
        browser.close()
        Path('/tmp/mice-editor-browser-done').write_text(json.dumps(results))
        print('PASS:', results, '; no JavaScript errors; validation errors visible')


if __name__ == '__main__':
    main()
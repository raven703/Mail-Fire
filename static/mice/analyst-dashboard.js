/* Search category names locally; preserve actual category IDs. */
(() => {
  function initialize(){
    document.querySelectorAll('[data-analyst-categories]').forEach(root=>{
      if(root.dataset.ready)return;
      root.dataset.ready='1';
      const search=root.querySelector('[data-category-search]');
      const options=[...root.querySelectorAll('[data-category-option]')];
      const summary=root.querySelector('[data-category-summary]');
      const normalize=s=>s.normalize('NFKC').toLocaleLowerCase('ru').trim();
      search.addEventListener('input',e=>{
        e.stopPropagation();
        const q=normalize(search.value);
        let count=0;
        options.forEach(row=>{row.hidden=!normalize(row.textContent+' '+row.querySelector('input').value).includes(q);if(!row.hidden)count++;});
        root.querySelector('[data-category-empty]').hidden=count>0;
      });
      search.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();e.stopPropagation();}if(e.key==='Escape'){root.querySelector('details').open=false;}});
      root.addEventListener('change',()=>{const n=options.filter(r=>r.querySelector('input').checked).length;summary.textContent=n?'Выбрано: '+n:'Все категории';});
      root.querySelector('[data-category-clear]').addEventListener('click',()=>{const checked=options.map(r=>r.querySelector('input')).filter(x=>x.checked);checked.forEach(x=>x.checked=false);if(checked.length)checked[0].dispatchEvent(new Event('change',{bubbles:true}));});
    });
  }
  document.addEventListener('DOMContentLoaded',initialize);
  document.addEventListener('htmx:afterSettle',initialize);
})();

/* Protected parser preview; selection stays local until form submission. */
(() => {
  function init(root) {
    for (const form of root.querySelectorAll('#visual-search-form')) {
      if (form.dataset.methodReady) continue;
      form.dataset.methodReady = '1';
      const method = form.elements.method;
      const update = () => {
        for (const panel of form.querySelectorAll('[data-visual-search-method]')) {
          panel.hidden = !panel.dataset.visualSearchMethod.split(' ').includes(method.value);
          panel.querySelectorAll('input, select, textarea').forEach(field => field.disabled = panel.hidden);
        }
      };
      method.addEventListener('change', update); update();
    }
    for (const panel of root.querySelectorAll('[data-visual-preview-url]')) {
      if (panel.dataset.ready) continue;
      panel.dataset.ready = '1';
      const form = panel.closest('form'), canvas = panel.querySelector('canvas'), ctx = canvas.getContext('2d');
      const status = panel.querySelector('[data-visual-status]'), crop = form.elements.crop;
      let image = null, start = null, box = null, generation = 0;
      const paint = () => {
        if (!image) return;
        ctx.drawImage(image, 0, 0, canvas.width, canvas.height);
        if (box) {
          ctx.strokeStyle = '#00a650'; ctx.lineWidth = Math.max(2,canvas.width/400);
          ctx.strokeRect(box[0]*canvas.width,box[1]*canvas.height,(box[2]-box[0])*canvas.width,(box[3]-box[1])*canvas.height);
        }
      };
      const reset = () => { box = null; start = null; crop.value = ''; paint(); };
      const point = e => { const r = canvas.getBoundingClientRect(); return [Math.max(0,Math.min(1,(e.clientX-r.left)/r.width)),Math.max(0,Math.min(1,(e.clientY-r.top)/r.height))]; };
      panel.querySelector('[data-visual-reset]').onclick = reset;
      const invalidate = () => { generation++; image = null; reset(); canvas.hidden = true; status.textContent = ''; };
      form.elements.file.addEventListener('change', invalidate);
      form.elements.page.addEventListener('change', invalidate);
      panel.querySelector('[data-visual-preview]').onclick = async () => {
        if (!form.elements.file.files.length) { status.textContent = 'Выберите файл.'; return; }
        invalidate(); const token = generation; status.textContent = 'Подготовка страницы…';
        const data = new FormData(); for (const key of ['csrfmiddlewaretoken','file','page']) data.append(key,key==='file'?form.elements.file.files[0]:form.elements[key].value);
        try {
          const response = await fetch(panel.dataset.visualPreviewUrl,{method:'POST',body:data,credentials:'same-origin',cache:'no-store'});
          const result = await response.json(); if (!response.ok) throw Error(result.error||'Просмотр недоступен');
          if (token!==generation || !panel.isConnected) return;
          const picture = new Image(); picture.onload = () => { if(token!==generation||!panel.isConnected)return; image=picture; canvas.width=picture.naturalWidth; canvas.height=picture.naturalHeight; canvas.hidden=false; paint(); status.textContent='Выделите область или оставьте страницу целиком.'; };
          picture.src='data:image/jpeg;base64,'+result.image;
        } catch(e) { if(token===generation)status.textContent=e.message; }
      };
      canvas.onpointerdown = e => { if(!image)return; start=point(e); canvas.setPointerCapture(e.pointerId); };
      canvas.onpointermove = e => { if(!start)return; const p=point(e); box=[Math.min(start[0],p[0]),Math.min(start[1],p[1]),Math.max(start[0],p[0]),Math.max(start[1],p[1])]; paint(); };
      canvas.onpointerup = () => { start=null; if(box && box[2]-box[0]>.005 && box[3]-box[1]>.005){crop.value=JSON.stringify(box);status.textContent='Область выбрана.';}else reset(); };
      canvas.onpointercancel = reset;
    }
  }
  document.addEventListener('DOMContentLoaded',()=>init(document));
  document.addEventListener('htmx:afterSettle',()=>init(document));
})();

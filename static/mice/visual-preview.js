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
      const file = form.elements.file, page = form.elements.page;
      const resetButton = panel.querySelector('[data-visual-reset]');
      const source = panel.dataset.visualSourceUrl;
      const initialCrop = crop.value;
      let image = null, start = null, box = null, generation = 0;
      const parseBox = value => {
        try {
          const b = JSON.parse(value);
          return Array.isArray(b) && b.length === 4 && b.every(v => Number.isFinite(v) && v >= 0 && v <= 1)
            && b[0] < b[2] && b[1] < b[3] ? b : null;
        } catch { return null; }
      };
      const paint = () => {
        if (!image) return;
        const w = canvas.width, h = canvas.height;
        ctx.drawImage(image, 0, 0, w, h);
        if (box) {
          const [x1,y1,x2,y2] = [box[0]*w, box[1]*h, box[2]*w, box[3]*h];
          ctx.fillStyle = 'rgba(0,0,0,.24)';
          ctx.fillRect(0,0,w,y1); ctx.fillRect(0,y2,w,h-y2);
          ctx.fillRect(0,y1,x1,y2-y1); ctx.fillRect(x2,y1,w-x2,y2-y1);
          ctx.strokeStyle = '#00a650'; ctx.lineWidth = Math.max(2,w/300);
          ctx.strokeRect(x1,y1,x2-x1,y2-y1);
        }
      };
      const describe = () => { status.textContent = box ? 'Область выбрана. Перетащите мышь, чтобы выделить заново.' : 'Используется вся страница. Перетащите мышь, чтобы выделить область.'; };
      const apply = value => { box = value; start = null; crop.value = box ? JSON.stringify(box) : ''; paint(); describe(); };
      resetButton.onclick = () => apply(null);
      const point = e => { const r = canvas.getBoundingClientRect(); return [Math.max(0,Math.min(1,(e.clientX-r.left-canvas.clientLeft)/Math.max(1,canvas.clientWidth))),Math.max(0,Math.min(1,(e.clientY-r.top-canvas.clientTop)/Math.max(1,canvas.clientHeight)))]; };
      const invalidate = () => { generation++; image = null; start = null; box = null; canvas.hidden = true; resetButton.disabled = true; status.textContent = ''; };
      const loadImage = (url, token, selection) => {
        const picture = new Image();
        picture.onload = () => {
          if(token!==generation||!panel.isConnected)return;
          image=picture; canvas.width=picture.naturalWidth; canvas.height=picture.naturalHeight;
          canvas.hidden=false; resetButton.disabled=false; apply(parseBox(selection));
        };
        picture.onerror = () => { if(token===generation)status.textContent='Не удалось показать страницу.'; };
        picture.src=url;
      };
      const showSource = selection => {
        invalidate();
        crop.value = selection;
        if (source) { status.textContent='Загрузка страницы…'; loadImage(source,generation,selection); }
      };
      const showUpload = async () => {
        if (!file.files.length) {
          if (source) showSource(crop.value);
          else status.textContent = 'Выберите файл.';
          return;
        }
        const selection = crop.value;
        invalidate(); const token = generation; status.textContent = 'Подготовка страницы…';
        const data = new FormData();
        data.append('csrfmiddlewaretoken',form.elements.csrfmiddlewaretoken.value);
        data.append('file',file.files[0]); data.append('page',page.value || '1');
        try {
          const response = await fetch(panel.dataset.visualPreviewUrl,{method:'POST',body:data,credentials:'same-origin',cache:'no-store'});
          const result = await response.json(); if (!response.ok) throw Error(result.error||'Просмотр недоступен');
          if (token!==generation || !panel.isConnected) return;
          loadImage('data:image/jpeg;base64,'+result.image,token,selection);
        } catch(e) { if(token===generation)status.textContent=e.message; }
      };
      file.addEventListener('change', () => {
        if (file.files.length) { crop.value=''; showUpload(); }
        else showSource(initialCrop);
      });
      page.addEventListener('change', () => {
        if (file.files.length) { crop.value=''; showUpload(); }
      });
      panel.querySelector('[data-visual-preview]').onclick = showUpload;
      canvas.onpointerdown = e => { if(!image || e.button!==0)return; start=point(e); canvas.setPointerCapture(e.pointerId); };
      canvas.onpointermove = e => { if(!start)return; const p=point(e); box=[Math.min(start[0],p[0]),Math.min(start[1],p[1]),Math.max(start[0],p[0]),Math.max(start[1],p[1])]; paint(); };
      canvas.onpointerup = e => {
        if (!start) return;
        const p=point(e), next=[Math.min(start[0],p[0]),Math.min(start[1],p[1]),Math.max(start[0],p[0]),Math.max(start[1],p[1])];
        apply(next[2]-next[0]>.005 && next[3]-next[1]>.005 ? next : parseBox(crop.value));
      };
      canvas.onpointercancel = () => apply(parseBox(crop.value));
      if(source) showSource(initialCrop);
    }
  }
  document.addEventListener('DOMContentLoaded',()=>init(document));
  document.addEventListener('htmx:afterSettle',()=>init(document));
})();

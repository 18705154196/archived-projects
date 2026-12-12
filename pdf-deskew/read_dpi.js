const fs = require('fs');
const { PDFDocument, PDFName, PDFRef, PDFDict, PDFStream } = require('pdf-lib');
(async () => {
  const bytes = fs.readFileSync(process.argv[2]);
  const pdf = await PDFDocument.load(bytes);
  const page = pdf.getPages()[0];
  const mb = page.node.MediaBox();
  const x1 = mb.lookup(0).valueOf(), y1 = mb.lookup(1).valueOf();
  const x2 = mb.lookup(2).valueOf(), y2 = mb.lookup(3).valueOf();
  const wpt = x2 - x1, hpt = y2 - y1;
  const res = page.node.Resources ? page.node.Resources() : undefined;
  const out = { pagePts: [wpt, hpt], images: [] };
  if (res && res.has(PDFName.of('XObject'))) {
    const xo = res.lookup(PDFName.of('XObject'));
    if (xo instanceof PDFDict) {
      for (const [k, v] of xo.entries()) {
        const obj = v instanceof PDFRef ? pdf.context.lookup(v) : v;
        const dict = obj instanceof PDFStream ? obj.dict : (obj instanceof PDFDict ? obj : null);
        if (!dict) continue;
        const sub = dict.lookup(PDFName.of('Subtype'));
        if (sub && sub.value && String(sub.value) === 'Image') {
          const w = dict.lookup(PDFName.of('Width')).valueOf();
          const h = dict.lookup(PDFName.of('Height')).valueOf();
          out.images.push({ name: String(k), w, h, dpiX: (w / (wpt / 72)).toFixed(1), dpiY: (h / (hpt / 72)).toFixed(1) });
        }
      }
    }
  }
  console.log(JSON.stringify(out, null, 2));
  console.log('A4 at 144dpi px =', Math.round(wpt/72*144), 'x', Math.round(hpt/72*144));
})().catch(e => { console.error('ERR', e.message); process.exit(1); });

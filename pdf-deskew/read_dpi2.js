const fs = require('fs');
const { PDFDocument, PDFName, PDFRef, PDFDict, PDFStream } = require('pdf-lib');
function scan(res, pdf, found) {
  if (!res) return;
  const xo = res.lookup(PDFName.of('XObject'));
  if (!(xo instanceof PDFDict)) return;
  for (const [k, v] of xo.entries()) {
    const obj = v instanceof PDFRef ? pdf.context.lookup(v) : v;
    const dict = obj instanceof PDFStream ? obj.dict : (obj instanceof PDFDict ? obj : null);
    if (!dict) { found.push({ name: String(k), type: 'unknown' }); continue; }
    const sub = dict.lookup(PDFName.of('Subtype'));
    const subStr = sub ? String(sub) : '?';
    if (subStr.indexOf('Image') >= 0) {
      let w = 0, h = 0;
      try { w = dict.lookup(PDFName.of('Width')).valueOf(); h = dict.lookup(PDFName.of('Height')).valueOf(); } catch (e) {}
      found.push({ name: String(k), sub: subStr, w, h });
    } else if (subStr.indexOf('Form') >= 0) {
      const fres = dict.lookup(PDFName.of('Resources'));
      const fdict = fres instanceof PDFRef ? pdf.context.lookup(fres) : fres;
      scan(fdict, pdf, found);
    }
  }
}
(async () => {
  const bytes = fs.readFileSync(process.argv[2]);
  const pdf = await PDFDocument.load(bytes);
  const page = pdf.getPages()[0];
  const mb = page.node.MediaBox();
  const wpt = mb.lookup(2).valueOf() - mb.lookup(0).valueOf();
  const hpt = mb.lookup(3).valueOf() - mb.lookup(1).valueOf();
  const found = [];
  const res = page.node.Resources ? page.node.Resources() : undefined;
  scan(res, pdf, found);
  console.log('page pts', wpt, hpt);
  for (const f of found) {
    if (f.w) console.log(f.name, f.sub, f.w + 'x' + f.h, 'DPI~', (f.w / (wpt / 72)).toFixed(0));
    else console.log(f.name, f.sub || f.type);
  }
  if (!found.length) console.log('no XObject images found (may be inline)');
})().catch(e => { console.error('ERR', e.message); process.exit(1); });

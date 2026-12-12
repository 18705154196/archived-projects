const fs = require('fs');
const zlib = require('zlib');
const { PDFDocument, PDFName, PDFRef, PDFDict, PDFStream } = require('pdf-lib');
(async () => {
  const bytes = fs.readFileSync(process.argv[2]);
  const out = process.argv[3] || '/d/pdf-deskew/_extracted.jpg';
  const pdf = await PDFDocument.load(bytes);
  const page = pdf.getPages()[0];
  const res = page.node.Resources();
  const xo = res.lookup(PDFName.of('XObject'));
  let info = null, written = null, method = null;
  for (const [k, v] of xo.entries()) {
    const obj = v instanceof PDFRef ? pdf.context.lookup(v) : v;
    const dict = obj instanceof PDFStream ? obj.dict : (obj instanceof PDFDict ? obj : null);
    if (!dict) continue;
    const sub = dict.lookup(PDFName.of('Subtype'));
    if (sub && String(sub).indexOf('Image') >= 0) {
      const w = dict.lookup(PDFName.of('Width')).valueOf();
      const h = dict.lookup(PDFName.of('Height')).valueOf();
      info = { name: String(k), w, h };
      const raw = Buffer.from(obj.getContents());
      let data = raw, ok = false;
      // raw is Flate-compressed (zlib 789c). inflate to get the JPEG (DCT) stream.
      try { const inf = zlib.inflateSync(raw); if (inf[0] === 0xFF && inf[1] === 0xD8) { data = inf; method = 'inflate'; ok = true; } } catch (e) { console.log('inflate err', e.message); }
      if (!ok && raw[0] === 0xFF && raw[1] === 0xD8) { data = raw; method = 'raw'; ok = true; }
      if (ok) { fs.writeFileSync(out, data); written = out; }
      break;
    }
  }
  console.log(JSON.stringify({ info, method, written, size: written ? fs.statSync(written).size : 0 }, null, 2));
})().catch(e => { console.error('ERR', e.message); process.exit(1); });

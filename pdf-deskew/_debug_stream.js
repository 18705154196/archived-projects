const fs = require('fs');
const { PDFDocument, PDFName, PDFRef, PDFDict, PDFStream } = require('pdf-lib');
(async () => {
  const bytes = fs.readFileSync(process.argv[2]);
  const pdf = await PDFDocument.load(bytes);
  const page = pdf.getPages()[0];
  const res = page.node.Resources();
  const xo = res.lookup(PDFName.of('XObject'));
  for (const [k, v] of xo.entries()) {
    const obj = v instanceof PDFRef ? pdf.context.lookup(v) : v;
    const dict = obj instanceof PDFStream ? obj.dict : (obj instanceof PDFDict ? obj : null);
    if (!dict) continue;
    const sub = dict.lookup(PDFName.of('Subtype'));
    if (sub && String(sub).indexOf('Image') >= 0) {
      console.log('ctor', obj.constructor.name);
      console.log('has getContents', typeof obj.getContents, 'has getRawStream', typeof obj.getRawStream);
      let c = null, r = null;
      try { c = obj.getContents(); } catch (e) { console.log('getContents err', e.message); }
      try { r = obj.getRawStream(); } catch (e) { console.log('getRawStream err', e.message); }
      console.log('contents', c ? (c.length + ' len, head ' + Buffer.from(c.slice(0,4)).toString('hex')) : c);
      console.log('rawstream', r ? (r.length + ' len, head ' + Buffer.from(r.slice(0,4)).toString('hex')) : r);
      console.log('content field', obj.content ? obj.content.length : 'none');
      break;
    }
  }
})().catch(e => { console.error('ERR', e.message); process.exit(1); });

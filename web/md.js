// Markdown for mail bodies and conversation messages, shared by the PC and mobile pages.
// marked turns the text into HTML and DOMPurify cleans it: the text comes from agents,
// so it is not trusted. Only the tags and attributes Markdown needs survive — <img>,
// style, class and id are dropped, so mail cannot fetch, restyle or clobber the page.
// Links open in a new tab. index.html and mobile.html load both libraries before this file.
window.OrreryMd = (function () {
  const options = {gfm: true, breaks: true};  // Single newlines become <br>, as in chat.
  const TAGS = ['p', 'br', 'strong', 'em', 'del', 's', 'code', 'pre', 'blockquote',
    'ul', 'ol', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'hr', 'a',
    'table', 'thead', 'tbody', 'tr', 'th', 'td'];
  const ATTRS = ['href', 'title', 'target', 'rel', 'align', 'colspan', 'rowspan'];
  DOMPurify.addHook('afterSanitizeAttributes', (node) => {
    if (node.tagName !== 'A') return;
    const href = node.getAttribute('href') || '';
    if (!/^(https?:|mailto:)/i.test(href)) node.removeAttribute('href');
    node.setAttribute('target', '_blank');
    node.setAttribute('rel', 'noopener noreferrer');
  });
  function render(text) {
    if (!text) return '';
    return DOMPurify.sanitize(marked.parse(String(text), options),
      {ALLOWED_TAGS: TAGS, ALLOWED_ATTR: ATTRS, ALLOW_DATA_ATTR: false});
  }
  return {render};
})();
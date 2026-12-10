// Turns the messages on screen into a Markdown transcript and downloads it.
// Text is cleaned the same way ChatMessage cleans it for "Copy": question
// blocks and <think> traces are dropped, everything else stays as Markdown.
import { extractQuestionBlock } from "./questionBlock";

function messageText(msg) {
  let text = typeof msg.responseText === 'string' ? msg.responseText : '';
  let images = 0;
  if (!text) {
    if (Array.isArray(msg.content)) {
      const parts = [];
      msg.content.forEach((part) => {
        if (!part) return;
        if (typeof part === 'string') parts.push(part);
        else if (part.type === 'text' && part.text) parts.push(part.text);
        else if (part.type === 'image_url') images += 1;
      });
      text = parts.join('\n');
    } else if (msg.content != null) {
      text = typeof msg.content === 'string' ? msg.content : String(msg.content);
    }
  }
  const { cleaned } = extractQuestionBlock(text);
  return {
    text: (cleaned || '').replace(/<think>[\s\S]*?<\/think>/g, '').trim(),
    images,
  };
}

export function chatToMarkdown(messages, { title = 'Kautilya chat', exportedAt = new Date() } = {}) {
  const lines = [
    `# ${title}`,
    '',
    `_Exported from Kautilya AI on ${exportedAt.toLocaleString()}_`,
  ];
  for (const msg of messages || []) {
    if (msg.role !== 'user' && msg.role !== 'assistant') continue;
    const { text, images } = messageText(msg);
    const files = (Array.isArray(msg.files) ? msg.files : []).map(f => f?.name).filter(Boolean);
    if (!text && !files.length && !images) continue;
    lines.push('', '---', '', msg.role === 'user' ? '### You' : '### Kautilya', '');
    if (files.length) lines.push(`_Attached: ${files.join(', ')}_`, '');
    if (images) lines.push(`_${images} image${images > 1 ? 's' : ''} attached_`, '');
    if (text) lines.push(text);
  }
  return `${lines.join('\n')}\n`;
}

function safeFilename(title) {
  const slug = (title || 'chat')
    .toLowerCase()
    .replace(/[^a-z0-9ऀ-ॿ]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 60);
  const day = new Date().toISOString().slice(0, 10);
  return `${slug || 'chat'}-${day}.md`;
}

export function downloadChatMarkdown(messages, title) {
  const markdown = chatToMarkdown(messages, { title: title || 'Kautilya chat' });
  const blob = new Blob([markdown], { type: 'text/markdown;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = safeFilename(title);
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

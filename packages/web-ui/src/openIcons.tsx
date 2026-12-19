import type { ComponentChildren } from 'preact';
import type { AdapterId } from './types';
import { ic } from './icons';

// Only used by lazy pages and dialogs.
export const Archive = ic('M2 4h20v5H2ZM4 9v11h16V9M10 13h4');
export const ArrowLeft = ic('M19 12H5M12 19l-7-7 7-7');
export const ArrowUp = ic('M12 19V5M5 12l7-7 7 7');
export const ChevronRight = ic('m9 18 6-6-6-6');
export const Clock = ic('M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20ZM12 6v6l4 2');
export const Copy = ic('M8 8h12a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H10a2 2 0 0 1-2-2V10a2 2 0 0 1 2-2M4 16a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2');
export const FileText = ic('M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8ZM14 2v6h6M8 13h8M8 17h8M8 9h2');
export const Files = ic('M15 2H9a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h9a2 2 0 0 0 2-2V7ZM15 2v5h5M4 7v13a2 2 0 0 0 2 2h10');
export const Film = ic('M2 4h20v16H2ZM7 4v16M17 4v16M2 8h5M2 12h20M2 16h5M17 8h5M17 16h5');
export const FolderKanban = ic('M4 20h16a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9l-2-2H4a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2ZM8 10v4M12 10v2M16 10v6');
export const FolderOpen = ic('M2 6a2 2 0 0 1 2-2h5l2 2h9a2 2 0 0 1 2 2v2H2ZM2 10h20l-2 9a2 2 0 0 1-2 1H6a2 2 0 0 1-2-1Z');
export const ImageIcon = ic('M3 3h18v18H3ZM9 9a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3ZM21 15l-5-5L5 21');
export const Music = ic('M9 18V5l12-2v13M6 21a3 3 0 1 0 0-6 3 3 0 0 0 0 6ZM18 19a3 3 0 1 0 0-6 3 3 0 0 0 0 6Z');
export const Paperclip = ic('m21.4 11.1-9.2 9.2a6 6 0 0 1-8.5-8.5l9.2-9.2a4 4 0 0 1 5.6 5.6l-9.2 9.2a2 2 0 0 1-2.8-2.8l8.5-8.5');
export const RefreshCw = ic('M21 12a9 9 0 0 0-15.4-6.4L3 8M3 3v5h5M3 12a9 9 0 0 0 15.4 6.4L21 16M16 16h5v5');
export const Save = ic('M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2ZM17 21v-8H7v8M7 3v5h8');
export const Search = ic('M11 3a8 8 0 1 0 0 16 8 8 0 0 0 0-16ZM21 21l-4.3-4.3');
export const UploadCloud = ic('M16 16l-4-4-4 4M12 12v9M20.4 18.4A5 5 0 0 0 18 9h-1.3A8 8 0 1 0 3 16.3');

function Icon({ children, size }: { children: ComponentChildren; size?: number }) {
  return <svg class="icon" width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65"
    stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">{children}</svg>;
}

export const ChipIcon = () => <Icon><rect x="5" y="5" width="14" height="14" rx="2"/><rect x="9" y="9" width="6" height="6" rx="1"/><path d="M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3"/></Icon>;
export const CodexIcon = () => <Icon><path d="m12 2 8 5v10l-8 5-8-5V7zM4 7l8 5 8-5m-8 5v10M8 4.5l8 5V15m-8-5v5l4 2.5"/></Icon>;
export const AgyIcon = () => <Icon><path d="m12 2 4 8 6 2-6 2-4 8-4-8-6-2 6-2z"/><path d="M12 7v10m-5-5h10"/></Icon>;
export const ClaudeIcon = () => <Icon><path d="M12 2v20M2 12h20M5 5l14 14m0-14L5 19M8 3l8 18m5-13L3 16"/></Icon>;
export const UploadIcon = () => <Icon><path d="M12 16V3m-5 5 5-5 5 5M4 15v5a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-5"/></Icon>;
export const RadarIcon = () => <Icon><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><path d="m12 12 8-8"/><circle cx="12" cy="12" r="1" fill="currentColor"/></Icon>;
export const PaletteIcon = () => <Icon size={15}><path d="M12 3a9 9 0 0 0 0 18h2a2 2 0 0 0 1.3-3.5 1.4 1.4 0 0 1 1-2.5H18a3 3 0 0 0 3-3 9 9 0 0 0-9-9Z"/><path d="M7 12h.01M9 7.5h.01m5 0h.01m3.5 3.5h.01" stroke-width="3"/></Icon>;
export const TerminalIcon = () => <Icon><rect x="3" y="4" width="18" height="16" rx="2"/><path d="m7 8 4 4-4 4m6 0h4"/></Icon>;
export const SendIcon = () => <Icon><path d="m22 2-7 20-4-9-9-4 20-7ZM22 2 11 13"/></Icon>;
export const StopIcon = () => <Icon><rect x="6" y="6" width="12" height="12" rx="2"/></Icon>;
export const CheckIcon = () => <Icon><path d="m4 12 5 5L20 6"/></Icon>;
export const CloseIcon = () => <Icon><path d="m6 6 12 12M18 6 6 18"/></Icon>;
export const SparkIcon = () => <Icon><path d="M12 2c.8 6 4 9.2 10 10-6 .8-9.2 4-10 10C11.2 16 8 12.8 2 12c6-.8 9.2-4 10-10Z"/></Icon>;

const marks = new Map([
  ['opencode', 'M19 8V4H5v16h14v-8h-7'], ['gemini-cli', 'm12 2 3 7 7 3-7 3-3 7-3-7-7-3 7-3z'],
  ['kimi-code', 'M5 4v16M19 4 5 14m6-4 8 10'], ['qwen-code', 'M20 11a8 8 0 1 1-16 0 8 8 0 0 1 16 0Zm-6 3 7 7'],
  ['pi-rpc', 'M3 8h18M8 8v11m8-11v8q0 3 4 3'], ['dsh', 'M4 5h7a7 7 0 0 1 0 14H4z'],
]);
export const AgentIcon = ({ id }: { id: AdapterId }) => {
  const mark = marks.get(id);
  return id === 'codex' ? <CodexIcon/> : id === 'agy-acp' ? <AgyIcon/> : id === 'claude-code' ? <ClaudeIcon/>
    : mark ? <Icon><path d={mark}/></Icon> : <TerminalIcon/>;
};

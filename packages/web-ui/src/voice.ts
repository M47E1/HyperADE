import type { VNode } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';
import { language, t } from './i18n';
import { transcribe, watchStt } from './composerApi';

type Recognition = new () => {
  lang: string; start(): void; stop(): void; abort(): void;
  onresult(e: { results: { transcript: string }[][] }): void; onerror(): void; onend(): void;
};
const speech = globalThis as typeof globalThis & { SpeechRecognition?: Recognition; webkitSpeechRecognition?: Recognition };
const Recognizer = speech.SpeechRecognition ?? speech.webkitSpeechRecognition;
const types = ['audio/webm', 'audio/ogg', 'audio/mp4', 'audio/wav', 'audio/mpeg'];

export async function record(mimeType: string, signal: AbortSignal, ready: (stop: () => void) => void) {
  const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  let timer: number | undefined;
  try {
    signal.throwIfAborted();
    return await new Promise<Blob>((resolve, reject) => {
      const recorder = new MediaRecorder(stream, { mimeType });
      const chunks: Blob[] = [];
      let bytes = 0;
      const stop = () => { if (recorder.state === 'recording') recorder.stop(); };
      recorder.ondataavailable = ({ data }) => {
        bytes += data.size;
        if (bytes > 10 * 1024 * 1024) { stop(); reject(); }
        else chunks.push(data);
      };
      recorder.onerror = () => reject();
      recorder.onstop = () => bytes ? resolve(new Blob(chunks, { type: mimeType })) : reject();
      signal.addEventListener('abort', () => { stop(); reject(); }, { once: true });
      recorder.start(500);
      timer = window.setTimeout(stop, 60_000);
      ready(stop);
    });
  } finally {
    clearTimeout(timer);
    stream.getTracks().forEach(track => track.stop());
  }
}

function recognize(signal: AbortSignal, ready: (stop: () => void) => void) {
  return new Promise<string>((resolve, reject) => {
    const recognition = new Recognizer!();
    recognition.lang = language === 'zh-CN' ? language : navigator.language;
    recognition.onresult = event => resolve(event.results[0][0].transcript);
    recognition.onerror = () => reject();
    recognition.onend = () => resolve('');
    signal.addEventListener('abort', () => { recognition.abort(); reject(); }, { once: true });
    recognition.start();
    ready(() => recognition.stop());
  });
}

export default function VoiceButton({ local, insert, error, render }: {
  local: boolean; insert(text: string): void; error(message: string): void;
  render(label: string, listening: boolean, pending: boolean, toggle: () => void): VNode;
}) {
  const [byo, setByo] = useState<boolean | undefined>(local ? undefined : false);
  const [phase, setPhase] = useState<'idle' | 'pending' | 'listening'>('idle');
  const active = useRef<AbortController>();
  const stop = useRef<() => void>();
  useEffect(() => {
    const unwatch = local && watchStt(enabled => { active.current?.abort(); setByo(enabled); });
    return () => { if (unwatch) unwatch(); active.current?.abort(); };
  }, [local]);
  const mime = byo && local && typeof globalThis.MediaRecorder?.isTypeSupported === 'function'
    && typeof navigator.mediaDevices?.getUserMedia === 'function'
    ? types.find(type => MediaRecorder.isTypeSupported(type)) : undefined;
  if (byo === undefined || !(byo ? mime : Recognizer)) return null;
  const listening = phase === 'listening';
  const hint = listening ? t('voiceStop') : byo ? t('voiceByo') : t('voiceBrowser');
  async function start() {
    if (active.current) return stop.current?.();
    const task = active.current = new AbortController();
    const ready = (finish: () => void) => { stop.current = finish; setPhase('listening'); };
    setPhase('pending');
    try {
      let text: string;
      if (mime) {
        const audio = await record(mime, task.signal, ready);
        task.signal.throwIfAborted();
        setPhase('pending');
        text = (await transcribe(audio, task.signal)).text;
      } else text = await recognize(task.signal, ready);
      if (!task.signal.aborted && text.trim()) insert(text.trim());
    } catch { if (!task.signal.aborted) error(t('voiceFailed')); }
    finally { active.current = undefined; stop.current = undefined; setPhase('idle'); }
  }
  return render(hint, listening, phase === 'pending', start);
}

import { render } from 'preact';
import App from './App';
import { setLocale } from './i18n';

const root = document.getElementById('app');
if (root) void setLocale('auto').then(() => render(<App/>, root));

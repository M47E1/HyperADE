import { createScope } from './index';
import en from './scopes/settings.en';

export const { t, rich, useScope } = createScope(en, () => import('./scopes/settings.zh-CN').then(module => module.zhCN));

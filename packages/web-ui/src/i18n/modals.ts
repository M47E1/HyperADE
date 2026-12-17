import { createScope } from './index';
import en from './scopes/modals.en';

export const { t, rich, useScope } = createScope(en, () => import('./scopes/modals.zh-CN').then(module => module.zhCN));

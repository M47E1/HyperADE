import { createScope } from './index';
import en from './scopes/drop.en';

export const { t, rich, useScope } = createScope(en, () => import('./scopes/drop.zh-CN').then(module => module.zhCN));

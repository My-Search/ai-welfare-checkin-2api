/// <reference types="vite/client" />

interface AppUser {
  id: string;
  username: string;
  is_admin: boolean;
}

interface Window {
  /** 后端渲染 index.html 时注入的运行时配置（见 app/spa.py） */
  __BOOT__?: {
    user?: AppUser;
    zcodeTokensPerCredit?: number;
    staticVer?: Record<string, string>;
    version?: string;
  };
  ZCODE_TOKENS_PER_CREDIT?: number;
  /** 桌面壳注入的更新桥（见 desktop/src-tauri/src/main.rs） */
  __AWC_DESKTOP__?: {
    version?: string;
    platform?: string;
    arch?: string;
    installUpdate(path: string): Promise<void>;
  };
}

declare module "*.vue" {
  import type { DefineComponent } from "vue";
  const component: DefineComponent<object, object, unknown>;
  export default component;
}
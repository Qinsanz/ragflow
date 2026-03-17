// 应用配置管理
// 配置从 /conf.json 加载，方便部署时修改
// 本地开发可创建 /local.conf.json 覆盖配置，该文件不会被提交到 git

export interface AppConfig {
  appName: string;
  apiToken: string;
}

// 默认配置（作为后备）
// apiToken 为空时走正常登录模式，配置后使用系统级 token（嵌入模式）
const defaultConfig: AppConfig = {
  appName: 'RAGFlow',
  apiToken: '',
};

// 当前运行时配置
let runtimeConfig: AppConfig = { ...defaultConfig };

// 配置加载状态
let configLoaded = false;
let configLoadPromise: Promise<AppConfig> | null = null;

/**
 * 从 /conf.json 和 /local.conf.json 加载配置
 * local.conf.json 会覆盖 conf.json 中的配置
 */
export async function loadAppConfig(): Promise<AppConfig> {
  if (configLoaded) {
    return runtimeConfig;
  }

  if (configLoadPromise) {
    return configLoadPromise;
  }

  configLoadPromise = (async () => {
    let loadedConfig: Partial<AppConfig> = {};

    // 1. 先加载主配置 conf.json
    try {
      const response = await fetch('/conf.json');
      if (response.ok) {
        loadedConfig = await response.json();
        console.log('Main config loaded:', loadedConfig);
      } else {
        console.warn('Failed to load conf.json, using defaults');
      }
    } catch (e) {
      console.warn('Error loading conf.json, using defaults:', e);
    }

    // 2. 再加载本地配置 local.conf.json（如果存在）
    try {
      const localResponse = await fetch('/local.conf.json');
      if (localResponse.ok) {
        const localConfig = await localResponse.json();
        loadedConfig = { ...loadedConfig, ...localConfig };
        console.log('Local config loaded and applied:', localConfig);
      } else {
        console.debug('No local.conf.json found, skipping');
      }
    } catch (e) {
      console.debug('Error loading local.conf.json, skipping:', e);
    }

    // 合并配置
    runtimeConfig = { ...defaultConfig, ...loadedConfig };
    console.log('Final app config:', runtimeConfig);
    configLoaded = true;
    return runtimeConfig;
  })();

  return configLoadPromise;
}

/**
 * 获取当前配置（同步方式，必须在 loadAppConfig 之后调用）
 */
export function getAppConfig(): AppConfig {
  return runtimeConfig;
}

/**
 * 获取 API Token（嵌入模式的系统级 token）
 * 返回空字符串表示走正常登录模式
 */
export function getApiToken(): string {
  return runtimeConfig.apiToken;
}

/**
 * 设置配置（仅用于运行时覆盖，不会持久化）
 */
export function setAppConfig(config: Partial<AppConfig>): void {
  runtimeConfig = { ...runtimeConfig, ...config };
}

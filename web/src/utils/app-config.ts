// 应用配置管理
// 配置从 /conf.json 加载，方便部署时修改

export interface AppConfig {
  appName: string;
  apiBaseUrl: string;
  apiToken: string;
}

// 默认配置（作为后备）
const defaultConfig: AppConfig = {
  appName: 'RAGFlow',
  apiBaseUrl: 'http://192.168.0.234:29080',
  apiToken: 'Bearer ragflow-DnEYq5R0mwy4ecrATy7s9TuHS3grtU7cDEP9Lvy8gzY',
};

// 当前运行时配置
let runtimeConfig: AppConfig = { ...defaultConfig };

// 配置加载状态
let configLoaded = false;
let configLoadPromise: Promise<AppConfig> | null = null;

/**
 * 从 /conf.json 加载配置
 */
export async function loadAppConfig(): Promise<AppConfig> {
  if (configLoaded) {
    return runtimeConfig;
  }

  if (configLoadPromise) {
    return configLoadPromise;
  }

  configLoadPromise = (async () => {
    try {
      const response = await fetch('/conf.json');
      if (response.ok) {
        const loadedConfig = await response.json();
        runtimeConfig = { ...defaultConfig, ...loadedConfig };
        console.log('App config loaded:', runtimeConfig);
      } else {
        console.warn('Failed to load conf.json, using defaults');
      }
    } catch (e) {
      console.warn('Error loading conf.json, using defaults:', e);
    }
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
 * 获取 API Base URL
 */
export function getApiBaseUrl(): string {
  return runtimeConfig.apiBaseUrl;
}

/**
 * 获取 API Token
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

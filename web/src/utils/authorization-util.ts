import { Authorization, Token, UserInfo } from '@/constants/authorization';
import { getApiToken } from '@/utils/app-config';
const KeySet = [Authorization, Token, UserInfo];

const storage = {
  getAuthorization: () => {
    return localStorage.getItem(Authorization);
  },
  getToken: () => {
    return localStorage.getItem(Token);
  },
  getUserInfo: () => {
    return localStorage.getItem(UserInfo);
  },
  getUserInfoObject: () => {
    const userInfoStr = localStorage.getItem(UserInfo);
    return userInfoStr ? JSON.parse(userInfoStr) : null;
  },
  setAuthorization: (value: string) => {
    localStorage.setItem(Authorization, value);
  },
  setToken: (value: string) => {
    localStorage.setItem(Token, value);
  },
  setUserInfo: (value: string | Record<string, unknown>) => {
    const valueStr = typeof value !== 'string' ? JSON.stringify(value) : value;
    localStorage.setItem(UserInfo, valueStr);
  },
  setItems: (pairs: Record<string, string>) => {
    Object.entries(pairs).forEach(([key, value]) => {
      localStorage.setItem(key, value);
    });
  },
  removeAuthorization: () => {
    localStorage.removeItem(Authorization);
  },
  removeAll: () => {
    KeySet.forEach((x) => {
      localStorage.removeItem(x);
    });
  },
  setLanguage: (lng: string) => {
    localStorage.setItem('lng', lng);
  },
  getLanguage: (): string => {
    return localStorage.getItem('lng') as string;
  },
};

export const getAuthorization = () => {
  // 如果配置了 apiToken，使用 apiToken（嵌入模式）
  // 否则从 localStorage 获取用户登录的 token
  const apiToken = getApiToken();
  if (apiToken) {
    return apiToken;
  }
  return storage.getAuthorization();
};

export default storage;

// Will not jump to the login page
export function redirectToLogin() {
  // 如果配置了 apiToken，说明是嵌入模式，不跳转到登录页
  const apiToken = getApiToken();
  if (apiToken) {
    return;
  }
  // 否则跳转到登录页
  const env = import.meta.env;
  window.location.href = location.origin + `/login`;
}

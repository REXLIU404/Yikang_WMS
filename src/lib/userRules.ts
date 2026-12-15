// 用户名、密码规则：与后端 src/Backend/app/schemas/user.py 保持一致

// 给 <input pattern> 用（浏览器会自动加 ^...$）
export const USERNAME_PATTERN = '[A-Za-z0-9_.\\-\\u4e00-\\u9fff]+';
export const USERNAME_RULE = '用户名只能包含字母、数字、汉字和 _ . -，长度 3-50';
export const MIN_PASSWORD_CHARS = 8;
// bcrypt 只用密码的前 72 个字节；maxLength 按字符数算，汉字要另外按字节检查
export const MAX_PASSWORD_BYTES = 72;

const USERNAME_REGEX = new RegExp(`^${USERNAME_PATTERN}$`, 'u');

export function isValidUsername(username: string): boolean {
  return username.length >= 3 && username.length <= 50 && USERNAME_REGEX.test(username);
}

/** 密码不合规时返回原因，合规时返回 null。长度按字符数算（和后端一样，一个表情算 1 个） */
export function passwordProblem(password: string): string | null {
  if ([...password].length < MIN_PASSWORD_CHARS) {
    return `密码至少 ${MIN_PASSWORD_CHARS} 位`;
  }
  if (new TextEncoder().encode(password).length > MAX_PASSWORD_BYTES) {
    return '密码不能超过 72 个字节（约 72 个英文字符或 24 个汉字）';
  }
  return null;
}

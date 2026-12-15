import { useState } from 'react';
import { Link } from 'react-router-dom';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { apiService, userFacingError } from '@/services/api';
import { MAX_PASSWORD_BYTES, USERNAME_PATTERN, USERNAME_RULE, passwordProblem } from '@/lib/userRules';

const Register = () => {
  const [username, setUsername] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [fullName, setFullName] = useState('');
  const [phone, setPhone] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState(false);
  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setLoading(true);
    setError('');

    // 验证密码匹配
    if (password !== confirmPassword) {
      setError('两次输入的密码不一致');
      setLoading(false);
      return;
    }

    // minLength/maxLength 按 UTF-16 码元算（一个表情算 2 个），后端按字符和字节算：以这里为准
    const problem = passwordProblem(password);
    if (problem) {
      setError(problem);
      setLoading(false);
      return;
    }

    try {
      // 调用注册 API
      await apiService.register({
        username,
        email,
        password,
        full_name: fullName || undefined,
        phone: phone || undefined,
      });

      // 提交成功只是进了待审批队列，不自动跳转：要让人看清楚还不能登录
      setSuccess(true);
    } catch (err) {
      // 后端的业务原因（如"用户名已被使用"，400/409/422）直接给人看；网络错误、5xx 等英文信息用兜底提示
      setError(userFacingError(err, '注册失败，请检查输入信息'));
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="flex min-h-screen items-center justify-center bg-background">
      <form onSubmit={handleSubmit} className="w-full max-w-md space-y-4">
        <h1 className="text-2xl font-bold text-center">注册新用户</h1>

        {error && (
          <div role="alert" className="bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 text-red-600 dark:text-red-400 px-4 py-3 rounded">
            {error}
          </div>
        )}

        {success && (
          <div role="status" className="space-y-3 bg-green-50 dark:bg-green-900/20 border border-green-200 dark:border-green-800 text-green-600 dark:text-green-400 px-4 py-3 rounded">
            <p>注册申请已提交，管理员审批通过后才能登录。</p>
            <Button asChild variant="outline" size="sm">
              <Link to="/login">返回登录</Link>
            </Button>
          </div>
        )}

        <div className="space-y-2">
          <Input
            type="text"
            placeholder="用户名（3-50 位：字母、数字、汉字、_ . -）*"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            required
            minLength={3}
            maxLength={50}
            pattern={USERNAME_PATTERN}
            title={USERNAME_RULE}
            disabled={loading || success}
          />
          <Input
            type="email"
            placeholder="邮箱 *"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            required
            maxLength={100}
            disabled={loading || success}
          />
          <Input
            type="text"
            placeholder="姓名（可选）"
            value={fullName}
            onChange={(e) => setFullName(e.target.value)}
            maxLength={100}
            disabled={loading || success}
          />
          <Input
            type="tel"
            placeholder="手机号（可选）"
            value={phone}
            onChange={(e) => setPhone(e.target.value)}
            maxLength={20}
            disabled={loading || success}
          />
          <Input
            type="password"
            placeholder="密码（8-72 位）*"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
            minLength={8}
            maxLength={MAX_PASSWORD_BYTES}
            disabled={loading || success}
          />
          <Input
            type="password"
            placeholder="确认密码 *"
            value={confirmPassword}
            onChange={(e) => setConfirmPassword(e.target.value)}
            required
            disabled={loading || success}
          />
        </div>

        <Button type="submit" className="w-full" disabled={loading || success}>
          {loading ? '注册中...' : success ? '已提交' : '注册'}
        </Button>

        {!success && (
          <p className="text-sm text-center text-muted-foreground">
            已有账号？{' '}
            <Link to="/login" className="text-primary hover:underline">
              返回登录
            </Link>
          </p>
        )}
      </form>
    </div>
  );
};

export default Register;

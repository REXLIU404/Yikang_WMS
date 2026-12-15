import { useState } from 'react';
import { useNavigate, Link } from 'react-router-dom';
import { useAuthStore } from '@/stores';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { apiService, ApiRequestError, userFacingError } from '@/services/api';
const Login = () => {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const login = useAuthStore((state) => state.login);
  const navigate = useNavigate();

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setLoading(true);
    setError('');

    // 登录和取用户信息分开 catch：只有登录接口的 401 才是账号密码不对，
    // 登录成功后取用户信息失败不能再说"用户名或密码错误"
    let token: string;
    try {
      // 调用登录 API，获取token
      const loginResponse = await apiService.login(username, password);
      token = loginResponse.access_token;
    } catch (err) {
      if (err instanceof ApiRequestError && err.status === 401) {
        setError('用户名或密码错误');
      } else {
        // 如待审批、已停用的账号（400）：后端的中文原因直接给人看；其他的用兜底提示
        setError(userFacingError(err, '登录失败，请稍后重试'));
      }
      setLoading(false);
      return;
    }

    try {
      // 获取用户信息
      const user = await apiService.getCurrentUser();

      // 更新状态（传递token）
      login({
        id: user.id.toString(),
        name: user.full_name || user.username,
        email: user.email,
        account: user.username,
        role: user.role,
      }, token);

      // 跳转到首页
      navigate('/');
    } catch (err) {
      setError(userFacingError(err, '登录失败，请稍后重试'));
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="flex min-h-screen items-center justify-center bg-background">
      <form onSubmit={handleSubmit} className="w-full max-w-sm space-y-4">
        <h1 className="text-2xl font-bold text-center">仓库管理系统登录</h1>
        {error && (
          <div role="alert" className="bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 text-red-600 dark:text-red-400 px-4 py-3 rounded">
            {error}
          </div>
        )}
        <div className="space-y-2">
          <Input
            type="text"
            placeholder="用户名"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            required
            disabled={loading}
          />
          <Input
            type="password"
            placeholder="密码"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
            disabled={loading}
          />
        </div>
        <Button type="submit" className="w-full" disabled={loading}>
          {loading ? '登录中...' : '登录'}
        </Button>
        <p className="text-sm text-center text-muted-foreground">
          测试账号: admin / admin123
        </p>
        <p className="text-sm text-center text-muted-foreground">
          没有账号？{' '}
          <Link to="/register" className="text-primary hover:underline">
            立即注册
          </Link>
        </p>
      </form>
    </div>
  );
};

export default Login;
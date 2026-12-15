import { useCallback, useEffect, useRef, useState } from 'react';
import { format } from 'date-fns';
import { zhCN } from 'date-fns/locale';
import { AlertCircle, Check, Loader2, RefreshCw, UserPlus, X } from 'lucide-react';
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from '@/components/ui/alert-dialog';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Badge } from '@/components/ui/badge';
import { Button, buttonVariants } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { RoleBadge } from '@/components/RoleBadge';
import {
  ApiRequestError,
  apiService,
  userFacingError,
  type UserResponse,
  type UserRole,
} from '@/services/api';
import {
  MAX_PASSWORD_BYTES,
  USERNAME_PATTERN,
  USERNAME_RULE,
  isValidUsername,
  passwordProblem,
} from '@/lib/userRules';

// 叫法和设置页"个人资料 → 角色"一致
const ROLE_OPTIONS: { value: UserRole; label: string }[] = [
  { value: 'staff', label: '员工' },
  { value: 'manager', label: '仓库经理' },
  { value: 'tester', label: '测试员' },
  { value: 'admin', label: '管理员' },
];

const DEFAULT_ROLE: UserRole = 'staff';

interface NewUserForm {
  username: string;
  email: string;
  full_name: string;
  phone: string;
  role: UserRole;
  password: string;
  confirm_password: string;
}

const EMPTY_FORM: NewUserForm = {
  username: '',
  email: '',
  full_name: '',
  phone: '',
  role: DEFAULT_ROLE,
  password: '',
  confirm_password: '',
};

function roleLabel(role: string): string {
  return ROLE_OPTIONS.find((option) => option.value === role)?.label ?? role;
}

// 审批/拒绝时后端答 404 "用户不存在"，只会是别的管理员刚处理掉了这条申请；finally 里会刷新列表
function approvalError(err: unknown, fallback: string): string {
  if (err instanceof ApiRequestError && err.status === 404) {
    return '该账号已被其他管理员处理，列表已刷新';
  }
  return userFacingError(err, fallback);
}

function formatTime(value: string | null | undefined): string {
  if (!value) return '—';
  const date = new Date(value);
  // 非法日期交给 format 会抛错，整个标签页就白屏了
  return Number.isNaN(date.getTime()) ? '—' : format(date, 'PPp', { locale: zhCN });
}

interface UserManagementProps {
  onNotify: (message: string, type: 'success' | 'error') => void;
}

/** 设置页"用户管理"标签（只给管理员）：审批注册申请、直接建账号、查看全部账号 */
export const UserManagement = ({ onNotify }: UserManagementProps) => {
  const [pendingUsers, setPendingUsers] = useState<UserResponse[]>([]);
  const [allUsers, setAllUsers] = useState<UserResponse[]>([]);
  const [loading, setLoading] = useState(true);
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  // 每条待审批申请选的角色，没选过的按账号现有角色：待审批和手工停用的账号分不开（都是 is_active=False），
  // 一律按员工会把重新启用的经理/管理员悄悄降级
  const [pendingRoles, setPendingRoles] = useState<Record<number, UserRole>>({});
  const [busyIds, setBusyIds] = useState<ReadonlySet<number>>(() => new Set());
  const [form, setForm] = useState<NewUserForm>(EMPTY_FORM);
  const [creating, setCreating] = useState(false);

  // 按钮禁用要等下一次渲染才生效，连点两下仍会发两次请求：用 ref 同步拦住
  const busyRef = useRef(new Set<number>());
  const creatingRef = useRef(false);
  // 几次刷新同时在跑时只认最后一次，免得先发后到的旧结果把新列表盖掉
  const loadSeq = useRef(0);

  // 不依赖 onNotify：设置页每次渲染都会给一个新的 showToast，依赖它会让列表反复重新加载
  const loadUsers = useCallback(async () => {
    const seq = ++loadSeq.current;
    setLoading(true);
    try {
      const [pending, all] = await Promise.all([
        apiService.listUsers({ isActive: false }),
        apiService.listUsers(),
      ]);
      if (seq !== loadSeq.current) return;
      setPendingUsers(pending);
      setAllUsers(all);
      setLoadError(null);
      setLoaded(true);
      setPendingRoles((prev) => {
        const next: Record<number, UserRole> = {};
        for (const user of pending) {
          if (prev[user.id]) next[user.id] = prev[user.id];
        }
        return next;
      });
    } catch (err) {
      if (seq !== loadSeq.current) return;
      setLoadError(userFacingError(err, '加载用户列表失败，请稍后重试'));
    } finally {
      if (seq === loadSeq.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadUsers();
  }, [loadUsers]);

  const setRowBusy = (id: number, busy: boolean) => {
    if (busy) busyRef.current.add(id);
    else busyRef.current.delete(id);
    setBusyIds(new Set(busyRef.current));
  };

  // 处理成功的申请立刻从待审批里拿掉：后面的刷新若被更晚的一次顶掉，这一行不会先解锁、留着被再点一次。
  // 同时忘掉选过的角色：SQLite 会复用被删掉的最大 id，新申请不能沿用旧选择
  const removePending = (id: number) => {
    setPendingUsers((prev) => prev.filter((user) => user.id !== id));
    setPendingRoles((prev) => {
      const next = { ...prev };
      delete next[id];
      return next;
    });
  };

  const handleApprove = async (user: UserResponse) => {
    if (busyRef.current.has(user.id)) return;
    const role = pendingRoles[user.id] ?? (user.role as UserRole);
    setRowBusy(user.id, true);
    try {
      // 管理员没改角色就不传，后端保留账号原来的角色
      await apiService.approveUser(user.id, role !== user.role ? role : undefined);
      removePending(user.id);
      onNotify(`已通过 ${user.username} 的注册申请`, 'success');
    } catch (err) {
      onNotify(approvalError(err, '审批失败，请稍后重试'), 'error');
    } finally {
      // 失败时也刷新：多半是别的管理员已经处理过，列表过时了
      await loadUsers();
      setRowBusy(user.id, false);
    }
  };

  const handleReject = async (user: UserResponse) => {
    if (busyRef.current.has(user.id)) return;
    setRowBusy(user.id, true);
    try {
      await apiService.rejectUser(user.id);
      removePending(user.id);
      onNotify(`已拒绝 ${user.username} 的注册申请`, 'success');
    } catch (err) {
      onNotify(approvalError(err, '拒绝失败，请稍后重试'), 'error');
    } finally {
      await loadUsers();
      setRowBusy(user.id, false);
    }
  };

  const handleCreate = async (e: React.FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    if (creatingRef.current) return;

    if (!isValidUsername(form.username)) {
      onNotify(USERNAME_RULE, 'error');
      return;
    }
    if (form.password !== form.confirm_password) {
      onNotify('两次输入的密码不一致', 'error');
      return;
    }
    // minLength/maxLength 按 UTF-16 码元算，后端按字符和字节算：以这里为准
    const problem = passwordProblem(form.password);
    if (problem) {
      onNotify(problem, 'error');
      return;
    }

    creatingRef.current = true;
    setCreating(true);
    try {
      await apiService.createUser({
        username: form.username,
        email: form.email,
        password: form.password,
        full_name: form.full_name.trim() || undefined,
        phone: form.phone.trim() || undefined,
        role: form.role,
      });
      setForm(EMPTY_FORM);
      onNotify('账号已创建，可以直接登录', 'success');
      await loadUsers();
    } catch (err) {
      onNotify(userFacingError(err, '创建账号失败，请检查输入信息'), 'error');
    } finally {
      creatingRef.current = false;
      setCreating(false);
    }
  };

  const updateForm = (field: Exclude<keyof NewUserForm, 'role'>, value: string) => {
    setForm((prev) => ({ ...prev, [field]: value }));
  };

  const firstLoad = !loaded && loading;

  return (
    <div className="space-y-6">
      {loadError && (
        <Alert variant="destructive">
          <AlertCircle className="h-4 w-4" />
          <AlertDescription className="flex items-center justify-between gap-4">
            <span>{loadError}</span>
            <Button variant="outline" size="sm" onClick={() => void loadUsers()} disabled={loading}>
              重试
            </Button>
          </AlertDescription>
        </Alert>
      )}

      {/* 待审批 */}
      <Card>
        <CardHeader className="flex flex-row items-start justify-between gap-4 space-y-0">
          <div className="space-y-1.5">
            <div className="flex items-center gap-2">
              <CardTitle>待审批的注册申请</CardTitle>
              {pendingUsers.length > 0 && <Badge variant="secondary">{pendingUsers.length}</Badge>}
            </div>
            <CardDescription>通过后对方就能登录；拒绝会删除这条申请</CardDescription>
          </div>
          <Button variant="outline" size="sm" onClick={() => void loadUsers()} disabled={loading}>
            <RefreshCw className={`mr-2 h-4 w-4 ${loading ? 'animate-spin' : ''}`} />
            刷新
          </Button>
        </CardHeader>
        <CardContent>
          {firstLoad ? (
            <div className="flex items-center justify-center gap-2 py-8 text-muted-foreground">
              <Loader2 className="h-5 w-5 animate-spin" />
              加载中...
            </div>
          ) : !loaded ? null : pendingUsers.length === 0 ? (
            <p className="py-8 text-center text-sm text-muted-foreground">暂无待审批的注册申请</p>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>用户名</TableHead>
                  <TableHead>姓名</TableHead>
                  <TableHead>邮箱</TableHead>
                  <TableHead>手机号</TableHead>
                  <TableHead>注册时间</TableHead>
                  <TableHead>角色</TableHead>
                  <TableHead className="text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {pendingUsers.map((user) => {
                  const busy = busyIds.has(user.id);
                  const selectedRole = pendingRoles[user.id] ?? (user.role as UserRole);
                  // Radix 只在 value 为空时才显示 placeholder：角色不在选项里（老账号的遗留角色）就传空，
                  // 让 placeholder 把原角色名显示出来，否则触发器是空白的
                  const roleValue = ROLE_OPTIONS.some((option) => option.value === selectedRole)
                    ? selectedRole
                    : '';
                  return (
                    <TableRow key={user.id}>
                      <TableCell className="font-medium">{user.username}</TableCell>
                      <TableCell>{user.full_name || '—'}</TableCell>
                      <TableCell>{user.email}</TableCell>
                      <TableCell>{user.phone || '—'}</TableCell>
                      <TableCell className="whitespace-nowrap">{formatTime(user.created_at)}</TableCell>
                      <TableCell>
                        <div className="flex flex-col items-start gap-1">
                          <Select
                            value={roleValue}
                            onValueChange={(value) =>
                              setPendingRoles((prev) => ({ ...prev, [user.id]: value as UserRole }))
                            }
                            disabled={busy}
                          >
                            <SelectTrigger className="w-28" aria-label={`${user.username} 的角色`}>
                              <SelectValue placeholder={roleLabel(user.role)} />
                            </SelectTrigger>
                            <SelectContent>
                              {ROLE_OPTIONS.map((option) => (
                                <SelectItem key={option.value} value={option.value}>
                                  {option.label}
                                </SelectItem>
                              ))}
                            </SelectContent>
                          </Select>
                          {/* 新注册的都是员工：角色不是员工说明是被停用的老账号，不是新申请 */}
                          {user.role !== 'staff' && (
                            <Badge variant="outline" className="whitespace-nowrap">
                              原角色：{roleLabel(user.role)}
                            </Badge>
                          )}
                        </div>
                      </TableCell>
                      <TableCell>
                        <div className="flex justify-end gap-2">
                          <Button size="sm" onClick={() => void handleApprove(user)} disabled={busy}>
                            {busy ? (
                              <Loader2 className="mr-1 h-4 w-4 animate-spin" />
                            ) : (
                              <Check className="mr-1 h-4 w-4" />
                            )}
                            通过
                          </Button>
                          <AlertDialog>
                            <AlertDialogTrigger asChild>
                              {/* 后端只删员工账号（其他角色一律 409）：不是员工就不让点，免得弹窗确认完才报错 */}
                              <Button
                                size="sm"
                                variant="outline"
                                disabled={busy || user.role !== 'staff'}
                                title={user.role !== 'staff' ? '只能拒绝角色为员工的注册申请' : undefined}
                              >
                                <X className="mr-1 h-4 w-4" />
                                拒绝
                              </Button>
                            </AlertDialogTrigger>
                            <AlertDialogContent>
                              <AlertDialogHeader>
                                <AlertDialogTitle>拒绝 {user.username} 的注册申请？</AlertDialogTitle>
                                <AlertDialogDescription>
                                  {/* Description 本身是 <p>，里面不能再套 <p> */}
                                  <span className="block">
                                    注册时间：{formatTime(user.created_at)}；角色：{roleLabel(user.role)}
                                  </span>
                                  <span className="block">拒绝后会删除这条注册申请，对方可以重新注册。</span>
                                </AlertDialogDescription>
                              </AlertDialogHeader>
                              <AlertDialogFooter>
                                <AlertDialogCancel>取消</AlertDialogCancel>
                                <AlertDialogAction
                                  className={buttonVariants({ variant: 'destructive' })}
                                  onClick={() => void handleReject(user)}
                                >
                                  确认拒绝
                                </AlertDialogAction>
                              </AlertDialogFooter>
                            </AlertDialogContent>
                          </AlertDialog>
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>

      {/* 新建账号 */}
      <Card>
        <CardHeader>
          <CardTitle>新建账号</CardTitle>
          <CardDescription>管理员建的账号不用审批，建好就能登录</CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={handleCreate} className="space-y-4">
            <div className="grid gap-4 md:grid-cols-2">
              <div className="space-y-2">
                <Label htmlFor="new-user-username">用户名 *</Label>
                <Input
                  id="new-user-username"
                  placeholder="3-50 位：字母、数字、汉字、_ . -"
                  value={form.username}
                  onChange={(e) => updateForm('username', e.target.value)}
                  required
                  minLength={3}
                  maxLength={50}
                  pattern={USERNAME_PATTERN}
                  title={USERNAME_RULE}
                  autoComplete="off"
                  disabled={creating}
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="new-user-email">邮箱 *</Label>
                <Input
                  id="new-user-email"
                  type="email"
                  value={form.email}
                  onChange={(e) => updateForm('email', e.target.value)}
                  required
                  maxLength={100}
                  autoComplete="off"
                  disabled={creating}
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="new-user-full-name">姓名（可选）</Label>
                <Input
                  id="new-user-full-name"
                  value={form.full_name}
                  onChange={(e) => updateForm('full_name', e.target.value)}
                  maxLength={100}
                  autoComplete="off"
                  disabled={creating}
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="new-user-phone">手机号（可选）</Label>
                <Input
                  id="new-user-phone"
                  type="tel"
                  value={form.phone}
                  onChange={(e) => updateForm('phone', e.target.value)}
                  maxLength={20}
                  autoComplete="off"
                  disabled={creating}
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="new-user-role">角色</Label>
                <Select
                  value={form.role}
                  onValueChange={(value) => setForm((prev) => ({ ...prev, role: value as UserRole }))}
                  disabled={creating}
                >
                  <SelectTrigger id="new-user-role">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {ROLE_OPTIONS.map((option) => (
                      <SelectItem key={option.value} value={option.value}>
                        {option.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div className="hidden md:block" />
              <div className="space-y-2">
                <Label htmlFor="new-user-password">密码 *</Label>
                <Input
                  id="new-user-password"
                  type="password"
                  placeholder="8-72 位"
                  value={form.password}
                  onChange={(e) => updateForm('password', e.target.value)}
                  required
                  minLength={8}
                  maxLength={MAX_PASSWORD_BYTES}
                  // 不让浏览器把管理员自己保存的密码填进来
                  autoComplete="new-password"
                  disabled={creating}
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="new-user-confirm-password">确认密码 *</Label>
                <Input
                  id="new-user-confirm-password"
                  type="password"
                  value={form.confirm_password}
                  onChange={(e) => updateForm('confirm_password', e.target.value)}
                  required
                  autoComplete="new-password"
                  disabled={creating}
                />
              </div>
            </div>
            <div className="flex justify-end">
              <Button type="submit" disabled={creating}>
                {creating ? (
                  <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                ) : (
                  <UserPlus className="mr-2 h-4 w-4" />
                )}
                创建账号
              </Button>
            </div>
          </form>
        </CardContent>
      </Card>

      {/* 全部账号 */}
      <Card>
        <CardHeader>
          <CardTitle>全部账号</CardTitle>
          <CardDescription>包括还没通过审批的账号</CardDescription>
        </CardHeader>
        <CardContent>
          {firstLoad ? (
            <div className="flex items-center justify-center gap-2 py-8 text-muted-foreground">
              <Loader2 className="h-5 w-5 animate-spin" />
              加载中...
            </div>
          ) : !loaded ? null : allUsers.length === 0 ? (
            <p className="py-8 text-center text-sm text-muted-foreground">暂无账号</p>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>用户名</TableHead>
                  <TableHead>姓名</TableHead>
                  <TableHead>邮箱</TableHead>
                  <TableHead>角色</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead>创建时间</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {allUsers.map((user) => (
                  <TableRow key={user.id}>
                    <TableCell className="font-medium">{user.username}</TableCell>
                    <TableCell>{user.full_name || '—'}</TableCell>
                    <TableCell>{user.email}</TableCell>
                    <TableCell>
                      <RoleBadge role={user.role} />
                    </TableCell>
                    <TableCell>
                      {user.is_active ? (
                        <Badge variant="default">已启用</Badge>
                      ) : user.role === 'staff' ? (
                        <Badge variant="outline">待审批</Badge>
                      ) : (
                        // 新注册的都是员工，停用的经理/管理员不是待审批
                        <Badge variant="outline">已停用</Badge>
                      )}
                    </TableCell>
                    <TableCell className="whitespace-nowrap">{formatTime(user.created_at)}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>
    </div>
  );
};

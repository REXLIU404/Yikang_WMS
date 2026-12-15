import { create } from 'zustand';
import { persist, createJSONStorage } from 'zustand/middleware';
import {
  apiService,
  ApiRequestError,
  Product as ApiProduct,
  InventoryItem as ApiInventoryItem,
  ProductCategory,
  Distributor as ApiDistributor,
  SalesOrder as ApiSalesOrder,
} from '@/services/api';

// Auth Store
interface User {
  id: string;
  name: string;
  email: string;
  account: string;
  role: string;
}

interface AuthState {
  user: User | null;
  isAuthenticated: boolean;
  token: string | null;
  login: (user: User, token: string) => void;
  logout: () => void;
  setUser: (user: User) => void;
  initializeAuth: () => void;
}

// 登录状态存在 localStorage 里的键（别的标签页改了它，本页的 storage 监听见文件末尾）
const AUTH_STORAGE_KEY = 'warehouse-auth';

export const useAuthStore = create<AuthState>()(
  persist(
    (set, get) => ({
      user: null,
      isAuthenticated: false,
      token: null,
      login: (user: User, token: string) => {
        // 上一个用户没退出登录，就在 /login 登录了别的账号：先清掉他的 AI 对话。同一个用户重新登录时留着
        claimAIConversations(user.id);
        // 保存token到localStorage和apiService
        apiService.setToken(token);
        set({ user, isAuthenticated: true, token });
      },
      logout: () => {
        // 清除token
        apiService.clearToken();
        set({ user: null, isAuthenticated: false, token: null });
        // 浏览器里存着的 AI 对话也清掉：不然同一浏览器的下一个用户会看到，还会接着用上一个用户的对话 id
        resetAIConversations();
      },
      setUser: (user: User) => {
        set({ user });
      },
      initializeAuth: () => {
        // 初始化时检查token
        const token = apiService.getToken();
        if (token) {
          // 先按存着的用户认一遍 AI 对话：/users/me 失败（网络错误、5xx）时会话照样按它恢复
          const storedUser = get().user;
          if (storedUser) {
            claimAIConversations(storedUser.id);
          }
          // 结果回来之前已经退出登录、换了账号（token 变了）：这是旧 token 的结果，整个丢掉，不能再作用到现在的会话上
          const tokenChanged = () => apiService.getToken() !== token || localStorage.getItem('access_token') !== token;
          // Token存在，尝试获取当前用户信息
          apiService.getCurrentUser()
            .then((userData) => {
              if (tokenChanged()) return;
              const user = {
                id: userData.id.toString(),
                name: userData.full_name || userData.username,
                email: userData.email,
                account: userData.username,
                role: userData.role,
              };
              // token 可能是另一个用户的（在 /login 登录到一半失败了）：按服务器说的用户再认一遍
              claimAIConversations(user.id);
              set({ user, isAuthenticated: true, token });
            })
            .catch((error: unknown) => {
              if (tokenChanged()) return;
              // 400（账号被停用："账号已被停用，请联系管理员"）、401（token 无效，多半是过期了）、403：这个账号不能再用了，
              // 同退出登录，连 AI 对话一起清掉。网络错误、404、408、429、部署时后端重启的 5xx 不算：
              // token、用户和 AI 对话都留着，等后端好了接着用
              if (error instanceof ApiRequestError && [400, 401, 403].includes(error.status)) {
                get().logout();
              } else {
                console.warn('暂时无法验证登录状态，先保留登录:', error);
              }
            });
        }
      },
    }),
    {
      name: AUTH_STORAGE_KEY,
      storage: createJSONStorage(() => localStorage),
      partialize: (state) => ({
        token: state.token,
        user: state.user,
        isAuthenticated: state.isAuthenticated,
      }),
    }
  )
);

// UI Store
interface UIState {
  sidebarOpen: boolean;
  theme: 'light' | 'dark' | 'system';
  showAnimations: boolean;
  showTooltips: boolean;
  aiSettings: {
    enabled: boolean;
    autoSuggestions: boolean;
    voiceInput: boolean;
    contextMemory: string;
    responseSpeed: string;
  };
  notifications: Array<{
    id: string;
    title: string;
    message: string;
    type: 'info' | 'warning' | 'error' | 'success';
    timestamp: Date;
  }>;
  setTheme: (theme: 'light' | 'dark' | 'system') => void;
  setShowAnimations: (show: boolean) => void;
  setShowTooltips: (show: boolean) => void;
  setAISettings: (settings: Partial<UIState['aiSettings']>) => void;
  toggleSidebar: () => void;
  toggleTheme: () => void;
  addNotification: (notification: Omit<UIState['notifications'][0], 'id' | 'timestamp'>) => void;
  removeNotification: (id: string) => void;
}

export const useUIStore = create<UIState>()(
  persist(
    (set) => ({
      sidebarOpen: true,
      theme: 'system', // 默认跟随系统，更现代的做法
      showAnimations: true,
      showTooltips: true,
      aiSettings: {
        enabled: true,
        autoSuggestions: true,
        voiceInput: false,
        contextMemory: 'session',
        responseSpeed: 'balanced',
      },
      notifications: [
        {
          id: '1',
          title: 'Low Stock Alert',
          message: 'iPhone 14 Pro stock is running low (5 units remaining)',
          type: 'warning',
          timestamp: new Date()
        },
        {
          id: '2',
          title: 'Order Completed',
          message: 'Order #WH-2024-001 has been successfully processed',
          type: 'success',
          timestamp: new Date()
        }
      ],
      setTheme: (theme) => set({ theme }),
      setShowAnimations: (show) => set({ showAnimations: show }),
      setShowTooltips: (show) => set({ showTooltips: show }),
      setAISettings: (settings) => set((state) => {
        const newSettings = { ...state.aiSettings, ...settings };
        return { aiSettings: newSettings };
      }),
      toggleSidebar: () => set((state) => ({ sidebarOpen: !state.sidebarOpen })),
      toggleTheme: () => set((state) => {
        const newTheme = state.theme === 'light' ? 'dark' : 'light';
        document.documentElement.classList.toggle('dark', newTheme === 'dark');
        return { theme: newTheme };
      }),
      addNotification: (notification) => set((state) => ({
        notifications: [
          { ...notification, id: Date.now().toString(), timestamp: new Date() },
          ...state.notifications
        ]
      })),
      removeNotification: (id) => set((state) => ({
        notifications: state.notifications.filter(n => n.id !== id)
      })),
    }),
    {
      name: 'warehouse-settings',
      storage: createJSONStorage(() => localStorage),
      partialize: (state) => ({
        theme: state.theme,
        aiSettings: state.aiSettings,
        sidebarOpen: state.sidebarOpen,
        showAnimations: state.showAnimations,
        showTooltips: state.showTooltips,
      }),
    }
  )
);

// --- 库存 Store (实时数据) ---
export interface InventoryProduct {
  id: number;
  name: string;
  sku: string;
  category: string;
  quantity: number;
  reservedQuantity: number;
  price: number;
  status: 'in-stock' | 'low-stock' | 'out-of-stock';
  updatedAt?: string;
}

interface InventoryFilters {
  category: string;
  status: string;
  search: string;
}

interface InventoryState {
  products: InventoryProduct[];
  inventoryItems: ApiInventoryItem[];
  categories: string[];
  loading: boolean;
  error: string | null;
  initialized: boolean;
  filters: InventoryFilters;
  loadInventory: () => Promise<void>;
  setFilters: (filters: Partial<InventoryFilters>) => void;
}

const LOW_STOCK_THRESHOLD = 12;

export const useInventoryStore = create<InventoryState>((set, get) => ({
  products: [],
  inventoryItems: [],
  categories: ['全部'],
  loading: false,
  error: null,
  initialized: false,
  filters: {
    category: '全部',
    status: '全部',
    search: '',
  },
  async loadInventory() {
    if (get().loading) {
      return;
    }
    set({ loading: true, error: null });
    try {
      const [products, inventoryItems, categories] = await Promise.all([
        apiService.getProducts(),
        apiService.getInventoryItems(),
        apiService.getProductCategories(),
      ]);

      const categoryMap = new Map<number, string>(
        categories.map((item) => [item.id, item.name])
      );

      const aggregated = inventoryItems.reduce<Record<number, { quantity: number; reserved: number }>>(
        (acc, item) => {
          const record = acc[item.productId] || { quantity: 0, reserved: 0 };
          record.quantity += item.quantity ?? 0;
          record.reserved += item.reservedQuantity ?? 0;
          acc[item.productId] = record;
          return acc;
        },
        {}
      );

      const enrichedProducts: InventoryProduct[] = products.map((product: ApiProduct) => {
        const inventory = aggregated[product.id] || { quantity: 0, reserved: 0 };
        const quantity = inventory.quantity;
        const status: InventoryProduct['status'] = quantity <= 0
          ? 'out-of-stock'
          : quantity < LOW_STOCK_THRESHOLD
            ? 'low-stock'
            : 'in-stock';

        return {
          id: product.id,
          name: product.name,
          sku: product.sku,
          category: categoryMap.get(product.categoryId ?? 0) ?? '未分类',
          quantity,
          reservedQuantity: inventory.reserved,
          price: product.price,
          status,
          updatedAt: product.updatedAt,
        };
      });

      const categoryNames = Array.from(
        new Set(enrichedProducts.map((product) => product.category))
      );

      set({
        products: enrichedProducts,
        inventoryItems,
        categories: ['全部', ...categoryNames],
        loading: false,
        initialized: true,
      });
    } catch (error) {
      set({
        error: error instanceof Error ? error.message : '加载库存失败',
        loading: false,
      });
    }
  },
  setFilters: (filters) => set((state) => ({
    filters: { ...state.filters, ...filters },
  })),
}));

// --- 销售与经销商 Store ---
export interface Distributor {
  id: number;
  name: string;
  contactPerson: string;
  phone: string;
  region: string;
  createdAt: string;
}

export interface SalesOrder {
  id: number;
  orderCode: string;
  distributorId: number;
  productId: number;
  productName: string;
  quantity: number;
  totalValue: number;
  orderDate: Date;
  createdAt: string;
}

interface SalesState {
  distributors: Distributor[];
  orders: SalesOrder[];
  loading: boolean;
  error: string | null;
  initialized: boolean;
  load: () => Promise<void>;
  getSalesByDistributor: (distributorId: number) => SalesOrder[];
}

export const useSalesStore = create<SalesState>((set, get) => ({
  distributors: [],
  orders: [],
  loading: false,
  error: null,
  initialized: false,
  async load() {
    if (get().loading) {
      return;
    }
    set({ loading: true, error: null });
    try {
      const [distributors, orders] = await Promise.all([
        apiService.getDistributors(),
        apiService.getSalesOrders(),
      ]);

      const orderViews: SalesOrder[] = orders.map((order: ApiSalesOrder) => ({
        id: order.id,
        orderCode: order.orderCode,
        distributorId: order.distributorId,
        productId: order.productId,
        productName: order.productName,
        quantity: order.quantity,
        totalValue: order.totalValue,
        orderDate: new Date(order.orderDate),
        createdAt: order.createdAt,
      }));

      const distributorViews: Distributor[] = distributors.map((dist: ApiDistributor) => ({
        id: dist.id,
        name: dist.name,
        contactPerson: dist.contactPerson,
        phone: dist.phone,
        region: dist.region,
        createdAt: dist.createdAt,
      }));

      set({
        distributors: distributorViews,
        orders: orderViews,
        loading: false,
        initialized: true,
      });
    } catch (error) {
      set({
        error: error instanceof Error ? error.message : '加载销售数据失败',
        loading: false,
      });
    }
  },
  getSalesByDistributor: (distributorId) =>
    get().orders.filter((order) => order.distributorId === distributorId),
}));
// AI Store with persistence
interface AIMessage {
  id: string;
  content: string;
  role: 'user' | 'assistant';
  timestamp: Date;
}

interface AIState {
  isOpen: boolean;
  isLoading: boolean;
  messages: AIMessage[];
  conversationId: string | null;
  // 存着的 AI 对话是哪个用户的（login 时对比，换了用户就清掉）
  ownerId: string | null;
  // 对话被清掉（退出登录、换了用户）的次数，不存进 localStorage：发请求时记下，回答回来时变了就丢掉这条回答
  epoch: number;
  suggestions: string[];
  toggleChat: () => void;
  addMessage: (content: string, role: 'user' | 'assistant') => void;
  setLoading: (loading: boolean) => void;
  setConversationId: (id: string | null) => void;
  clearMessages: () => void;
  newConversation: () => void;
}

const INITIAL_MESSAGE: AIMessage = {
  id: '1',
  content: '你好！我是益康库存助手。我可以帮您查询库存、分析销售趋势、检查低库存预警等。请问有什么可以帮您？',
  role: 'assistant',
  timestamp: new Date()
};

export const useAIStore = create<AIState>()(
  persist(
    (set) => ({
      isOpen: false,
      isLoading: false,
      messages: [INITIAL_MESSAGE],
      conversationId: null,
      ownerId: null,
      epoch: 0,
      suggestions: [
        '显示库存不足的商品',
        '查看各仓库库存分布',
        '分析近期销售趋势',
        '生成库存概览报告'
      ],
      toggleChat: () => set((state) => ({ isOpen: !state.isOpen })),
      addMessage: (content, role) => set((state) => ({
        messages: [
          ...state.messages,
          { id: Date.now().toString(), content, role, timestamp: new Date() }
        ]
      })),
      setLoading: (loading) => set({ isLoading: loading }),
      setConversationId: (id) => set({ conversationId: id }),
      clearMessages: () => set({
        messages: [INITIAL_MESSAGE],
        conversationId: null
      }),
      newConversation: () => set({
        messages: [INITIAL_MESSAGE],
        conversationId: null,
        isOpen: true
      }),
    }),
    {
      name: 'warehouse-ai-chat',
      storage: createJSONStorage(() => localStorage),
      partialize: (state) => ({
        messages: state.messages,
        conversationId: state.conversationId,
        ownerId: state.ownerId,
      }),
    }
  )
);

// AI 助手页自己存在 localStorage 里的对话列表、当前对话和它们是谁的
// （同 pages/AIAssistantPage.tsx 的 STORAGE_KEY、ACTIVE_CONV_KEY、OWNER_KEY）
const AI_ASSISTANT_PAGE_KEYS = [
  'warehouse-ai-conversations',
  'warehouse-ai-active-conversation',
  'warehouse-ai-conversations-owner',
];

/**
 * 退出登录、换了用户登录时清掉浏览器里存着的 AI 对话：浮动聊天框（persist 会把重置后的状态写回
 * warehouse-ai-chat）和 AI 助手页。epoch 加一：清之前发出、还没回来的请求（见 DraggableAI）不再写回。
 */
function resetAIConversations() {
  useAIStore.setState((state) => ({
    messages: [INITIAL_MESSAGE],
    conversationId: null,
    isOpen: false,
    isLoading: false,
    ownerId: null,
    epoch: state.epoch + 1,
  }));
  AI_ASSISTANT_PAGE_KEYS.forEach((key) => localStorage.removeItem(key));
}

/**
 * 浮动聊天框存着的 AI 对话归 userId：不是这个用户的（上一个用户没退出登录、另一个标签页写回的、
 * 升级前存的没有 owner）先清掉。AI 助手页的对话列表由页面自己按 owner 键比对
 */
function claimAIConversations(userId: string) {
  if (useAIStore.getState().ownerId !== userId) {
    resetAIConversations();
  }
  useAIStore.setState({ ownerId: userId });
}

/** warehouse-auth 里存着的用户 id（zustand persist 的格式 { state: { user } }）；没有或读不出来就是 null */
function storedUserId(raw: string | null): string | null {
  try {
    return JSON.parse(raw ?? 'null')?.state?.user?.id ?? null;
  } catch {
    return null;
  }
}

// 另一个标签页退出登录、换了用户登录：本页内存里还是上一个用户的 AI 对话（浮动聊天框、AI 助手页），
// 一有改动就会写回 localStorage，留给下一个用户。存着的用户和本页的不一样就刷新本页，按新的登录状态重新加载；
// 同一个用户（重新登录换了 token、改资料）不刷新。storage 事件只发给别的标签页，key 为 null 是别的标签页清空了 localStorage
if (typeof window !== 'undefined') {
  window.addEventListener('storage', (event) => {
    if (event.key !== AUTH_STORAGE_KEY && event.key !== null) return;
    if (storedUserId(event.newValue) !== (useAuthStore.getState().user?.id ?? null)) {
      window.location.reload();
    }
  });
}

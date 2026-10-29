// 应用入口：注册路由、加载全局样式后挂载到 index.html 的 #app。
import { createApp } from 'vue'
import App from './App.vue'
import router from './router'
import './styles.css'

createApp(App).use(router).mount('#app')

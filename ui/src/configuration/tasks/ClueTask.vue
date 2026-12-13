<script setup>
import { computed } from 'vue'
import { storeToRefs } from 'pinia'
import { useConfigStore } from '@/stores/config'
import TaskField from '../kit/TaskField.vue'
import TaskFields from '../kit/TaskFields.vue'

// 线索搜集与交流：线索怎样赠送，以及是否领取信息板上的信用。
const { clue_message_board_enable, leifeng_mode, clue_gift_friends } =
  storeToRefs(useConfigStore())

// 第 1 期只录入 UID；昵称备注由第 2 期的好友列表导入填充。编辑时按 UID 保留已有昵称。
const gift_uids = computed({
  get: () => clue_gift_friends.value.map((friend) => friend.uid).filter(Boolean),
  set: (uids) => {
    const names = new Map(clue_gift_friends.value.map((friend) => [friend.uid, friend.name]))
    clue_gift_friends.value = uids
      .map((uid) => uid.trim())
      .filter(Boolean)
      .map((uid) => ({ uid, name: names.get(uid) ?? '' }))
  }
})
</script>

<template>
  <TaskFields>
    <TaskField
      label="雷锋模式"
      inline
      :hint="leifeng_mode ? '赠送多余的线索' : '超过 9 个线索才赠送'"
    >
      <n-switch v-model:value="leifeng_mode" aria-label="雷锋模式" />
    </TaskField>
    <TaskField
      label="指定赠送好友"
      wide
      help="填写好友 UID（赠送页昵称后 # 的数字）后，赠送线索会优先送给名单内的好友；名单内的好友当前都不可赠送时，回退送给第一个可赠送的好友。只要名单非空，就会关闭游戏里的「快速传递」随机赠送。"
    >
      <n-dynamic-tags v-model:value="gift_uids" />
    </TaskField>
    <TaskField
      label="领取信息板信用"
      inline
      help="在线索流程和购物中进入信息板，领取上周结算或本周信用。也决定信用商店购物能否领取信息板信用，关闭线索搜集时仍然生效。"
    >
      <n-switch v-model:value="clue_message_board_enable" aria-label="领取信息板信用" />
    </TaskField>
  </TaskFields>
</template>

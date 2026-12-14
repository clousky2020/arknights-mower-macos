<script setup>
import { computed } from 'vue'
import { storeToRefs } from 'pinia'
import { useConfigStore } from '@/stores/config'
import TaskField from '../kit/TaskField.vue'
import TaskFields from '../kit/TaskFields.vue'

// 线索搜集与交流：线索怎样赠送，以及是否领取信息板上的信用。
const { clue_message_board_enable, leifeng_mode, clue_gift_friends } =
  storeToRefs(useConfigStore())

// 只维护一个指定好友 UID；留空即关闭定向赠送。昵称备注保留首项，供后续导入使用。
const gift_uid = computed({
  get: () => clue_gift_friends.value[0]?.uid ?? '',
  set: (value) => {
    const uid = (value || '').trim()
    const name = clue_gift_friends.value[0]?.name ?? ''
    clue_gift_friends.value = uid ? [{ uid, name }] : []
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
      label="指定赠送好友 UID"
      inline
      help="填写一个好友 UID（赠送页昵称后 # 的数字）后，赠送线索会优先送给该好友；该好友当前不可赠送时，回退送给第一个可赠送的好友，并关闭游戏里的「快速传递」随机赠送。留空则恢复默认赠送行为。"
    >
      <n-input
        v-model:value="gift_uid"
        placeholder="例如 4455"
        clearable
        :input-props="{ 'aria-label': '指定赠送好友 UID', inputmode: 'numeric' }"
        class="clue-gift-uid"
      />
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

<style scoped>
.clue-gift-uid {
  width: 200px;
}
</style>

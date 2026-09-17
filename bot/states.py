from aiogram.fsm.state import State, StatesGroup


class SubPayment(StatesGroup):
    waiting_receipt = State()


class SubDeny(StatesGroup):
    waiting_reason = State()


class TrackerRequest(StatesGroup):
    waiting_description = State()

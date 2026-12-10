-- Optional Data.lua contains matching data only. Missing/invalid data is inert.
-- No macro creation, macrotext, chat sending, saved numeric indices, or Lua eval.
-- Opaque disk IDs are NOT available for an exact API join: only a unique fresh
-- name + body + account/character scope match can enable an input OUT OF COMBAT.
-- Combat execution follows WoW's current macro-by-name semantics, NOT a frozen
-- body snapshot. Same-name replacement/duplicates cannot be immediately gated
-- during combat; protected changes are deferred until PLAYER_REGEN_ENABLED.
local data = PortClaimDeckData
-- Forever's newer UI namespaces, with legacy global compatibility.
local ChatEdit_GetActiveWindow = _G.ChatEdit_GetActiveWindow or (ChatFrameUtil and ChatFrameUtil.GetActiveWindow)
local ChatEdit_ActivateChat = _G.ChatEdit_ActivateChat or (ChatFrameUtil and ChatFrameUtil.ActivateChat)
local ChatEdit_UpdateHeader = _G.ChatEdit_UpdateHeader or (ChatFrameEditBoxMixin and ChatFrameEditBoxMixin.UpdateHeader)
local function selectedFrame()
    if FCFDock_GetSelectedWindow and GENERAL_CHAT_DOCK then
        return FCFDock_GetSelectedWindow(GENERAL_CHAT_DOCK)
    end
    return FCF_GetCurrentChatFrame and FCF_GetCurrentChatFrame() or SELECTED_CHAT_FRAME
end
local function notice(message)
    if DEFAULT_CHAT_FRAME and DEFAULT_CHAT_FRAME.AddMessage then
        DEFAULT_CHAT_FRAME:AddMessage("PortClaim: " .. message)
    end
end
if not CreateFrame or not InCombatLockdown
    or not GetBindingAction or not SetOverrideBindingClick or not ClearOverrideBindings then
    notice("Required binding/security API unavailable; companion disabled."); return
end
if InCombatLockdown() then
    notice("Loaded during combat; reload the companion out of combat."); return
end
local owner = CreateFrame("Frame", "PortClaimDeckOwner")
local macroButtons, chatButtons = {}, {}
local pending = false

local function configured()
    if type(data) ~= "table" or data.schema ~= 1 or type(data.slots) ~= "table"
        or type(data.character) ~= "string"
        or (data.general ~= "general" and data.general ~= "say") then return false end
    if data.character ~= "" then
        local _, realm, character = string.match(data.character, "^([^/]+)/([^/]+)/([^/]+)$")
        if not character or not UnitName or not GetRealmName
            or UnitName("player") ~= character or GetRealmName() ~= realm then return false end
    end
    return true
end

local function normalize(body)
    -- Cache CRLF framing is normalized by the catalog; no whitespace guessing.
    return type(body) == "string" and string.gsub(body, "\r\n", "\n") or nil
end

local function resolve(record)
    if type(record) ~= "table" or type(record.name) ~= "string"
        or type(record.body) ~= "string" or not GetNumMacros
        or not GetMacroInfo or not GetMacroBody then return nil end
    local accountCount, characterCount = GetNumMacros()
    local limit = MAX_ACCOUNT_MACROS
    if type(accountCount) ~= "number" or type(characterCount) ~= "number"
        or type(limit) ~= "number" or limit < accountCount then return nil end
    if record.scope ~= "account" and not (record.scope == "character"
        and record.character == data.character and data.character ~= "") then return nil end
    -- Refuse numeric-looking names rather than risk numeric-slot coercion by a
    -- client implementation. The catalog still displays them for explicit review.
    if record.name == "" or tonumber(record.name) then return nil end
    local nameCount, matches = 0, false
    local function check(index, scope)
        if GetMacroInfo(index) == record.name then
            nameCount = nameCount + 1
            if scope == record.scope and normalize(GetMacroBody(index)) == record.body then
                matches = true
            end
        end
    end
    -- Name dispatch is global: even a different-body duplicate in the OTHER
    -- scope is ambiguous. Never choose the first exact-body match in that case.
    for index = 1, accountCount do check(index, "account") end
    for index = limit + 1, limit + characterCount do check(index, "character") end
    if nameCount == 1 and matches then return record.name end
    return nil
end

for index = 1, 6 do
    local button = CreateFrame("Button", "PortClaimDeckMacro" .. index, UIParent,
        "SecureActionButtonTemplate")
    button:RegisterForClicks("AnyUp")
    button:SetAttribute('useOnKeyDown', false)
    button:SetAttribute('pressAndHoldAction', false)
    -- Match Forever's release-only secure-button pattern, without changing CVars.
    -- macro is a globally unique name, NEVER a persisted numeric index.
    macroButtons[index] = button
end

local function chatFrames()
    -- CHAT_FRAMES includes temporary windows on supported clients. Also retain
    -- numbered windows and the selected frame; never guess a whisper recipient.
    if type(NUM_CHAT_WINDOWS) ~= "number" or NUM_CHAT_WINDOWS < 0 or NUM_CHAT_WINDOWS > 128
        or (type(CHAT_FRAMES) == "table" and #CHAT_FRAMES > 128) then return nil end
    local frames, seen = {}, {}
    local function add(frame)
        if frame and not seen[frame] then
            seen[frame] = true
            frames[#frames + 1] = frame
        end
    end
    for index = 1, math.min(NUM_CHAT_WINDOWS or 0, 128) do add(_G["ChatFrame" .. index]) end
    if type(CHAT_FRAMES) == "table" then
        for index = 1, math.min(#CHAT_FRAMES, 128) do
            local name = CHAT_FRAMES[index]
            if type(name) == "string" then add(_G[name]) end
        end
    end
    add(selectedFrame())
    return frames
end

local function draftPresent()
    -- Inspect emptiness only; never capture, retain, or forward chat text.
    if ChatEdit_GetActiveWindow then
        local active = ChatEdit_GetActiveWindow()
        if active and active:GetText() ~= "" then return true end
    end
    local frames = chatFrames()
    if not frames then return true end -- Cannot safely inspect all draft destinations.
    for _, frame in ipairs(frames) do
        local box = frame.editBox or (frame.GetName and _G[frame:GetName() .. "EditBox"])
        if box and box:GetText() ~= "" then return true end
    end
    return false
end

local function openEditor(kind, target, frame)
    if draftPresent() then notice("Finish or clear the current draft first."); return end
    frame = frame or DEFAULT_CHAT_FRAME
    local box = frame and (frame.editBox or (frame.GetName and _G[frame:GetName() .. "EditBox"]))
    if not box or not ChatEdit_ActivateChat or not ChatEdit_UpdateHeader then
        notice("Chat editor API unavailable."); return
    end
    if box:GetText() ~= "" then notice("Destination has an existing draft."); return end
    -- Set destination before focusing: activation cannot carry a prior draft.
    box:SetAttribute("chatType", kind)
    if kind == "CHANNEL" then box:SetAttribute("channelTarget", target) end
    if kind == "WHISPER" then box:SetAttribute("tellTarget", target) end
    ChatEdit_UpdateHeader(box)
    ChatEdit_ActivateChat(box)
end

local function general()
    if data.general == "say" then openEditor("SAY"); return end
    if not GetChannelList then notice("Channel API unavailable."); return end
    local channels = {GetChannelList()}
    local label = type(GENERAL) == "string" and GENERAL or "General"
    local found
    for index = 1, #channels, 3 do
        local id, name, disabled = channels[index], channels[index + 1], channels[index + 2]
        if type(id) == "number" and id > 0 and type(name) == "string" and not disabled
            and (name == label or string.sub(name, 1, #label + 3) == label .. " - ") then
            if found then notice("General channel is ambiguous."); return end
            found = id
        end
    end
    if found then openEditor("CHANNEL", found) else notice("No joined General channel.") end
end

local function party()
    if not IsInGroup or not IsInRaid or not IsInGroup() or IsInRaid() then
        notice("Party chat requires a party, not a raid."); return
    end
    openEditor("PARTY")
end

local chooser = CreateFrame("Frame", "PortClaimDeckWhisperChooser", UIParent)
chooser:SetSize(300, 260)
chooser:SetPoint("CENTER")
chooser:Hide()
local choiceButtons = {}
local function whispers()
    local frames = {}
    for _, frame in ipairs(chatFrames() or {}) do
        if frame.inUse == true and frame.chatType == "WHISPER" and type(frame.chatTarget) == "string"
            and frame.chatTarget ~= "" and frame.chatTarget ~= " " then
            frames[#frames + 1] = frame
        end
    end
    return frames
end
local function whisper()
    if draftPresent() then notice("Finish or clear the current draft first."); return end
    chooser:Hide()
    local frames = whispers()
    local selected = selectedFrame()
    local target
    for _, frame in ipairs(frames) do
        if frame == selected then target = frame; break end
    end
    if not target and #frames == 1 then target = frames[1] end
    if target then openEditor("WHISPER", target.chatTarget, target); return end
    if #frames == 0 then notice("Open a whisper conversation in game first."); return end
    if #frames > 16 then notice("Select a whisper tab first (too many open choices)."); return end
    -- Ambiguous open whispers require an explicit in-game click. No /r or target guesses.
    for _, button in ipairs(choiceButtons) do button:Hide() end
    for index, frame in ipairs(frames) do
        local button = choiceButtons[index]
        if not button then
            button = CreateFrame("Button", nil, chooser, "UIPanelButtonTemplate")
            button:SetSize(280, 24)
            button:SetPoint("TOP", 0, -((index - 1) * 26))
            choiceButtons[index] = button
        end
        button:SetText(frame.chatTarget)
        local expectedFrame, expectedTarget = frame, frame.chatTarget
        button:SetScript("OnClick", function()
            chooser:Hide()
            for _, current in ipairs(whispers()) do
                if current == expectedFrame and current.chatTarget == expectedTarget then
                    openEditor("WHISPER", expectedTarget, current); return
                end
            end
            notice("Whisper conversation closed; choose again.")
        end)
        button:Show()
    end
    chooser:SetHeight(#frames * 26)
    chooser:Show()
    notice("Choose an existing whisper conversation on screen (F21 opens this list).")
end

for index, handler in ipairs({general, party, whisper}) do
    local button = CreateFrame("Button", "PortClaimDeckChat" .. index, UIParent)
    button:RegisterForClicks("AnyUp")
    button:SetScript("OnClick", function()
        if configured() then handler() else notice("Companion configuration/character is not valid.") end
    end)
    chatButtons[index] = button
end

local function bind(key, button)
    -- Never override an existing normal OR override binding from another addon.
    local normal = GetBindingAction(key, false)
    local effective = GetBindingAction(key, true)
    if (normal and normal ~= "") or (effective and effective ~= "") then
        notice(key .. " is already bound; leaving it unchanged."); return
    end
    SetOverrideBindingClick(owner, false, key, button:GetName(), "LeftButton")
end

local function refresh()
    if InCombatLockdown() then
        if not pending then
            notice("Macro/binding recheck deferred until combat ends. Keys still follow current in-game macros by name; same-name changes cannot be disabled during combat.")
        end
        pending = true
        return
    end
    pending = false
    ClearOverrideBindings(owner)
    for _, button in ipairs(macroButtons) do
        button:SetAttribute("type", nil)
        button:SetAttribute("macro", nil)
    end
    if not configured() then return end
    for index, button in ipairs(macroButtons) do
        local record = data.slots[index]
        local resolved = record and resolve(record)
        if resolved then
            button:SetAttribute("macro", resolved)
            button:SetAttribute("type", "macro")
            bind("F" .. (12 + index), button)
        elseif record then
            notice("Macro slot " .. index .. " is missing or ambiguous; disabled.")
        end
    end
    for index, button in ipairs(chatButtons) do bind("F" .. (18 + index), button) end
end
owner:RegisterEvent("PLAYER_LOGIN")
owner:RegisterEvent("UPDATE_MACROS")
owner:RegisterEvent("PLAYER_REGEN_ENABLED")
owner:RegisterEvent("UPDATE_BINDINGS")
owner:SetScript("OnEvent", function(_, event)
    if event == "PLAYER_LOGIN" and configured() then
        notice("Macro keys follow WoW macro-by-name semantics in combat, not frozen bodies. Same-name changes are rechecked after combat. Always /reload after exporting.")
    end
    if event == "PLAYER_REGEN_ENABLED" or event == "PLAYER_LOGIN"
        or event == "UPDATE_MACROS" or event == "UPDATE_BINDINGS" or pending then
        refresh()
    end
end)

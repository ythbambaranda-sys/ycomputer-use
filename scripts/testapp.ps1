# Temporary window for the interactive Rust integration test.
# It holds no user data and writes what really happened to it (text, clicks, drags...) to a JSON file, so the test
# compares against the app's own state instead of trusting what the MCP server reports.
param(
    [Parameter(Mandatory = $true)][string]$StateFile,
    [string]$Title = "Ycomputer use self-test",
    [string]$Label = "",
    [int]$Minutes = 4,  # closes by itself after this long, so it never lingers when a test is interrupted
    [switch]$Quiet  # stay far off-screen and never take the focus (for tests that run while you use the PC)
)

Add-Type -AssemblyName System.Windows.Forms, System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$script:state = [ordered]@{
    text = ""      # what the app was told through its change event - what a real app would go on to save
    shown = ""     # what the text box displays
    clicks = 0; option = $false; topIndex = 0; lastMouse = ""; dialog = ""; taps = 0
    dragX1 = -1; dragY1 = -1; dragX2 = -1; dragY2 = -1; dragMoves = 0
}
$script:lastJson = ""

if ($Quiet) {
    Add-Type -ReferencedAssemblies System.Windows.Forms -TypeDefinition @"
public class QuietForm : System.Windows.Forms.Form { protected override bool ShowWithoutActivation { get { return true; } } }
"@
}
$form = if ($Quiet) { New-Object QuietForm } else { New-Object System.Windows.Forms.Form }
$form.Text = $Title
$form.ClientSize = New-Object System.Drawing.Size(760, 470)
$form.StartPosition = if ($Quiet) { "Manual" } else { "CenterScreen" }
if ($Quiet) { $form.Location = New-Object System.Drawing.Point(-4000, -4000); $form.ShowInTaskbar = $false }
$form.FormBorderStyle = "FixedSingle"
$form.MaximizeBox = $false
$form.Font = New-Object System.Drawing.Font("Segoe UI", 10)

function Add-Control($type, $name, $x, $y, $w, $h) {
    $c = New-Object "System.Windows.Forms.$type"
    $c.AccessibleName = $name
    $c.Location = New-Object System.Drawing.Point($x, $y)
    $c.Size = New-Object System.Drawing.Size($w, $h)
    $form.Controls.Add($c)
    return $c
}

$notes = Add-Control "TextBox" "Notes" 16 16 440 150
$notes.Multiline = $true; $notes.AcceptsTab = $true; $notes.AcceptsReturn = $true
$notes.Add_TextChanged({ $script:state.text = $notes.Text })
$notes.Add_KeyDown({ if ($_.Control -and $_.KeyCode -eq "A") { $notes.SelectAll(); $_.SuppressKeyPress = $true } })

$count = Add-Control "Button" "Count me" 472 16 130 36
$count.Text = "Count me"
$count.Add_Click({ $script:state.clicks++ })

$option = Add-Control "CheckBox" "Enable option" 472 62 200 28
$option.Text = "Enable option"
$option.Add_CheckedChanged({ $script:state.option = $option.Checked })

$dialog = Add-Control "Button" "Open dialog" 472 100 130 36
$dialog.Text = "Open dialog"
$dialog.Add_Click({
    $script:state.dialog = "open"
    if ($Quiet) {  # same kind of modal dialog, but far off-screen so it doesn't get in anyone's way
        $d = New-Object QuietForm
        $d.Text = "Self-test dialog"; $d.StartPosition = "Manual"; $d.ShowInTaskbar = $false
        $d.Location = New-Object System.Drawing.Point(-4000, -4000)
        $ok = New-Object System.Windows.Forms.Button
        $ok.Text = "OK"; $ok.DialogResult = "OK"; $d.Controls.Add($ok)
        $r = $d.ShowDialog($form)
    } else {
        $r = [System.Windows.Forms.MessageBox]::Show($form, "Press OK to finish this step.", "Self-test dialog", "OKCancel")
    }
    $script:state.dialog = "$r"
})

$list = Add-Control "ListBox" "Items" 16 180 260 270
1..200 | ForEach-Object { [void]$list.Items.Add("Item $_") }

$canvas = Add-Control "Panel" "Canvas" 296 180 448 270
$canvas.BackColor = [System.Drawing.Color]::WhiteSmoke
$canvas.BorderStyle = "FixedSingle"
# A "button" the canvas only draws: no control, so nothing in the accessibility tree. click(name="Tap here") has to
# find it on the screen (OCR). Top right, away from where the self-test right-clicks and drags.
$tapRect = New-Object System.Drawing.Rectangle(300, 10, 130, 36)
$tapFont = New-Object System.Drawing.Font("Segoe UI", 12)
$canvas.Add_Paint({
    $g = $_.Graphics
    $g.FillRectangle([System.Drawing.Brushes]::LightSteelBlue, $tapRect)
    $g.DrawString("Tap here", $tapFont, [System.Drawing.Brushes]::Black, $tapRect.X + 28, $tapRect.Y + 7)
    $g.DrawString("Taps: $($script:state.taps)", $tapFont, [System.Drawing.Brushes]::Black, 10, 14)
})
# Read the event coordinates even if the pointer has moved before the handler runs.
$canvas.Add_MouseDown({
    $p = $canvas.PointToScreen($_.Location)
    $script:state.lastMouse = "$($_.Button)+$([System.Windows.Forms.Control]::ModifierKeys)"
    $script:state.dragX1 = $p.X; $script:state.dragY1 = $p.Y; $script:state.dragMoves = 0
    if ($tapRect.Contains($_.X, $_.Y)) { $script:state.taps++; $canvas.Invalidate() }
})
$canvas.Add_MouseMove({ if ($_.Button -ne "None") { $script:state.dragMoves++ } })
$canvas.Add_MouseUp({ $p = $canvas.PointToScreen($_.Location); $script:state.dragX2 = $p.X; $script:state.dragY2 = $p.Y })

if ($Label) {  # big text the agent must never be able to read (used by the trap window)
    $big = Add-Control "Label" $Label 472 140 280 36
    $big.Text = $Label
    $big.Font = New-Object System.Drawing.Font("Segoe UI", 18, [System.Drawing.FontStyle]::Bold)
    $notes.Height = 110
    $hint = Add-Control "Label" "Hint" 16 132 440 40
    $hint.Text = "This temporary desktop is part of the self-test.`nIt closes by itself in under a minute."
}
if (-not $Quiet) { $form.Add_Shown({ $form.Activate(); [void]$notes.Focus() }) }

$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 80
$timer.Add_Tick({
    $script:state.topIndex = $list.TopIndex
    $script:state.shown = $notes.Text
    $json = $script:state | ConvertTo-Json -Compress
    if ($json -ne $script:lastJson) {
        $script:lastJson = $json
        [System.IO.File]::WriteAllText($StateFile, $json, (New-Object System.Text.UTF8Encoding $false))
    }
})
$timer.Start()

# Never linger if the test is interrupted.
$quit = New-Object System.Windows.Forms.Timer
$quit.Interval = [Math]::Max(1, $Minutes) * 60000
$quit.Add_Tick({ $form.Close() })
$quit.Start()

[System.Windows.Forms.Application]::Run($form)

# WWNet -> InfoWorks ICM import library. See docs/ICM_EXCHANGE.md for the data contract.
#
# Ruby 2.4-compatible on purpose (ICM embeds an old Ruby): no gems, no require, never shells out.
# The launcher defines WWNET_DATA, WWNET_DATABASE, WWNET_GROUP, WWNET_NETWORK and loads this file;
# the entry point WWNetICM.run is called at the bottom when WWNET_DATA is defined.

module WWNetICM
  # Raised for conditions that end the run with one clear message (no stack trace).
  class Fatal < StandardError; end

  SUBCATCHMENT_TOTALS = [
    ['population', 'total_population', 'population'],
    ['trade_flow', 'total_trade_flow_m3s', 'trade_flow'],
    ['additional_foul_flow', 'total_additional_foul_flow_m3s', 'additional_foul_flow']
  ].freeze

  # ---------------------------------------------------------------- state / log

  def self.reset_state(data_dir)
    @data_dir = data_dir
    @stem = nil
    @log_lines = []
    @started = Time.now
    @refused_fields = {}   # "table.field" => message
    @written = {}          # table => rows written
    @refused_rows = {}     # table => [[id, message], ...]
    @bad_values = {}       # "table.field" => count of unparsable cells
  end

  def self.log(msg = '')
    line = msg.to_s
    @log_lines << line
    $stdout.puts(line)
    $stdout.flush
  end

  def self.log_path
    File.join(@data_dir, "#{@stem}_ICM_import_log.txt")
  end

  def self.save_log
    return if @data_dir.nil? || @stem.nil? || !File.directory?(@data_dir)
    File.open(log_path, 'wb') { |f| f.write(@log_lines.join("\n") + "\n") }
  rescue StandardError => e
    $stdout.puts("Could not write the log file: #{e.message}")
  end

  def self.fatal(msg)
    raise Fatal, msg
  end

  def self.constant_value(name)
    return nil unless Object.const_defined?(name)
    v = Object.const_get(name)
    v.nil? ? nil : v.to_s.strip
  end

  def self.ui_mode?
    return false unless defined?(WSApplication) && WSApplication.respond_to?(:ui?)
    WSApplication.ui? ? true : false
  rescue StandardError
    false
  end

  # ---------------------------------------------------------------- reading files

  def self.read_text(path)
    s = File.open(path, 'rb') { |f| f.read }
    s.force_encoding('UTF-8')
    s = s[1..-1] if s.start_with?("\uFEFF")
    s
  end

  def self.split_lines(text)
    text.split("\n", -1).map { |l| l.chomp("\r") }.reject { |l| l.empty? }
  end

  def self.read_manifest(dir)
    path = File.join(dir, 'manifest.tsv')
    fatal("manifest.tsv not found in #{dir}") unless File.file?(path)
    manifest = {}
    lines = split_lines(read_text(path))
    lines.each_with_index do |line, i|
      next if i == 0 && line.split("\t", -1)[0] == 'key'
      cells = line.split("\t", -1)
      manifest[cells[0]] = cells[1].to_s
    end
    fatal("manifest.tsv in #{dir} has no entries") if manifest.empty?
    manifest
  end

  # Returns [columns, rows]; columns = [[name, kind], ...]; rows = arrays of raw cell strings.
  def self.read_table(path)
    lines = split_lines(read_text(path))
    return [[], []] if lines.empty?
    columns = lines[0].split("\t", -1).map do |h|
      name, kind = h.split(':', 2)
      [name.to_s, (kind.nil? || kind.empty?) ? 's' : kind]
    end
    rows = lines[1..-1].map do |line|
      cells = line.split("\t", -1)
      cells << '' while cells.length < columns.length
      cells
    end
    [columns, rows]
  end

  # Cell -> Ruby value by kind; nil for a blank cell. Raises ArgumentError for an unparsable number.
  def self.convert_value(cell, kind)
    return nil if cell.nil? || cell.strip.empty?
    case kind
    when 'n'
      Float(cell.strip)
    when 'a'
      cell.strip.split(/\s+/).map { |t| Float(t) }
    else
      cell
    end
  end

  # Hash name => value for the non-blank cells of one row. Unparsable cells are counted and skipped.
  def self.row_values(table, columns, cells)
    values = {}
    columns.each_with_index do |(name, kind), i|
      begin
        v = convert_value(cells[i], kind)
      rescue ArgumentError
        key = "#{table}.#{name}"
        @bad_values[key] = (@bad_values[key] || 0) + 1
        v = nil
      end
      values[name] = v unless v.nil?
    end
    values
  end

  # ---------------------------------------------------------------- target

  # Returns [net, mo, db, description]; mo and db are nil in UI mode.
  def self.open_target
    if ui_mode?
      net = WSApplication.current_network
      fatal('UI mode: there is no open network. Open the target network first, then run the script.') if net.nil?
      return [net, nil, nil, 'the open network (UI mode)']
    end
    database = constant_value('WWNET_DATABASE')
    if database.nil? || database.empty?
      fatal('WWNET_DATABASE is blank. Set it in the launcher to the ICM database (.icmm file or workgroup database).')
    end
    group_name = constant_value('WWNET_GROUP')
    group_name = 'WWNet' if group_name.nil? || group_name.empty?
    net_name = constant_value('WWNET_NETWORK')
    net_name = "WWNet #{@stem}" if net_name.nil? || net_name.empty?

    db = WSApplication.open(database, false)
    fatal("Could not open the ICM database #{database}") if db.nil?
    group = db.find_root_model_object('Model Group', group_name)
    if group.nil?
      group = db.new_model_object('Model Group', group_name)
      log("Created model group '#{group_name}'")
    end
    final_name = free_name(group, net_name)
    log("Network name '#{net_name}' is taken; using '#{final_name}'") if final_name != net_name
    mo = group.new_model_object('Model Network', final_name)
    net = mo.open
    fatal("Could not open the new network '#{final_name}'") if net.nil?
    [net, mo, db, "model network '#{final_name}' in group '#{group_name}' of #{database}"]
  end

  def self.free_name(group, wanted)
    taken = []
    begin
      group.children.each { |c| taken << c.name.to_s }
    rescue StandardError => e
      log("Could not list the group's children (#{e.message}); assuming '#{wanted}' is free")
    end
    return wanted unless taken.include?(wanted)
    n = 2
    n += 1 while taken.include?("#{wanted} (#{n})")
    "#{wanted} (#{n})"
  end

  # ---------------------------------------------------------------- writing rows

  def self.field_skipped?(table, name)
    @refused_fields.key?("#{table}.#{name}")
  end

  def self.refuse_field(table, name, err)
    key = "#{table}.#{name}"
    return if @refused_fields.key?(key)
    @refused_fields[key] = err.message.to_s.gsub(/\s+/, ' ')
    log("Field refused by ICM: #{key}: #{@refused_fields[key]} (skipped for the rest of the run)")
  end

  def self.refuse_row(table, id, err)
    (@refused_rows[table] ||= []) << [id, err.message.to_s.gsub(/\s+/, ' ')]
  end

  def self.assign_fields(ro, table, values)
    values.each do |name, value|
      next if field_skipped?(table, name)
      begin
        ro[name] = value
      rescue StandardError => e
        refuse_field(table, name, e)
      end
    end
  end

  def self.row_id(table, values)
    case table
    when 'hw_node' then values['node_id']
    when 'hw_head_discharge' then values['head_discharge_id']
    when 'hw_subcatchment' then values['subcatchment_id']
    else
      "#{values['us_node_id']}.#{values['link_suffix']}"
    end
  end

  def self.write_row(net, table, values, id)
    ro = net.new_row_object(table)
    raise 'new_row_object returned nil' if ro.nil?
    assign_fields(ro, table, values)
    yield ro if block_given?
    ro.write
    @written[table] = (@written[table] || 0) + 1
  rescue StandardError => e
    refuse_row(table, id, e)
  end

  def self.write_table(net, table, columns, rows)
    rows.each do |cells|
      values = row_values(table, columns, cells)
      write_row(net, table, values, row_id(table, values))
    end
  end

  # hw_head_discharge: one row object per head_discharge_id, points go into the HDP_table blob.
  def self.write_hd_table(net, table, columns, rows)
    order = []
    points = {}
    rows.each do |cells|
      v = row_values(table, columns, cells)
      id = v['head_discharge_id']
      next if id.nil?
      unless points.key?(id)
        order << id
        points[id] = []
      end
      points[id] << [v['head'], v['discharge']]
    end
    order.each do |id|
      pts = points[id]
      write_row(net, table, { 'head_discharge_id' => id }, id) do |ro|
        set_blob(ro, table, pts)
      end
    end
  end

  def self.set_blob(ro, table, pts)
    return if field_skipped?(table, 'HDP_table')
    begin
      blob = ro['HDP_table']
      blob.length = pts.length
      pts.each_with_index do |(head, discharge), i|
        blob[i]['head'] = head unless head.nil?
        blob[i]['discharge'] = discharge unless discharge.nil?
      end
      blob.write
    rescue StandardError => e
      refuse_field(table, 'HDP_table', e)
    end
  end

  def self.write_tables(net, dir, manifest)
    tables = manifest['tables'].to_s.split(',').map { |t| t.strip }.reject { |t| t.empty? }
    log('Manifest lists no tables.') if tables.empty?
    tables.each do |table|
      path = File.join(dir, "#{table}.tsv")
      unless File.file?(path)
        log("#{table}: file #{table}.tsv not found, skipped")
        next
      end
      columns, rows = read_table(path)
      @written[table] ||= 0
      if table == 'hw_head_discharge'
        write_hd_table(net, table, columns, rows)
      else
        write_table(net, table, columns, rows)
      end
      expected = manifest["count_#{table}"]
      note = ''
      note = " (manifest says #{expected})" if expected && expected.to_s != '' && table != 'hw_head_discharge' && expected.to_s != rows.length.to_s
      log("#{table}: #{@written[table]} written, #{(@refused_rows[table] || []).length} refused of #{table == 'hw_head_discharge' ? 'curves' : 'file rows'}#{note}")
    end
  end

  # ---------------------------------------------------------------- totals

  def self.sum_field(net, table, field)
    total = 0.0
    net.row_objects(table).each do |ro|
      v = ro[field]
      total += v.to_f unless v.nil?
    end
    total
  end

  def self.report_totals(net, manifest)
    log('')
    log('Totals over hw_subcatchment (ICM after commit vs manifest):')
    SUBCATCHMENT_TOTALS.each do |field, key, label|
      begin
        icm = sum_field(net, 'hw_subcatchment', field)
        if manifest[key].nil? || manifest[key].to_s.strip.empty?
          log("  #{label}: ICM #{format('%.6g', icm)}, manifest has no #{key}")
          next
        end
        exp = Float(manifest[key])
        diff = exp == 0.0 ? (icm - exp).abs : (icm - exp) / exp
        log("  #{label}: ICM #{format('%.6g', icm)}, manifest #{format('%.6g', exp)}, relative difference #{format('%.3g', diff)}")
      rescue StandardError => e
        log("  #{label}: could not be summed (#{e.message})")
      end
    end
  end

  # ---------------------------------------------------------------- validation

  def self.csv_cell(value)
    s = value.to_s
    return s unless s =~ /[",\r\n]/
    '"' + s.gsub('"', '""') + '"'
  end

  def self.csv_line(cells)
    cells.map { |c| csv_cell(c) }.join(',')
  end

  def self.attr_of(obj, name)
    obj.respond_to?(name) ? obj.send(name) : ''
  rescue StandardError
    ''
  end

  def self.validation_row(v)
    %w[type code object_type object_id field message].map { |n| attr_of(v, n.to_sym).to_s.gsub(/[\r\n]+/, ' ') }
  end

  def self.validate_network(net)
    unless net.respond_to?(:validate)
      log('Validation skipped: this network does not offer validate.')
      return
    end
    result = net.validate(nil)
    rows = []
    if result.respond_to?(:each)
      result.each { |v| rows << validation_row(v) }
    end
    path = File.join(@data_dir, "#{@stem}_ICM_validation.csv")
    File.open(path, 'wb') do |f|
      f.write(csv_line(%w[type code object_type object_id field message]) + "\r\n")
      rows.each { |r| f.write(csv_line(r) + "\r\n") }
    end
    log('')
    log("Validation: #{rows.length} messages written to #{path}")
    by_type = Hash.new(0)
    by_code = Hash.new(0)
    rows.each do |r|
      by_type[r[0]] += 1
      by_code[r[1]] += 1
    end
    by_type.keys.sort.each { |k| log("  type #{k}: #{by_type[k]}") }
    by_code.keys.sort.each { |k| log("  code #{k}: #{by_code[k]}") }
  rescue StandardError => e
    log("Validation failed: #{e.message}")
  end

  # ---------------------------------------------------------------- commit

  def self.commit_network(mo, net, comment)
    if mo && mo.respond_to?(:commit)
      mo.commit(comment)
    elsif net.respond_to?(:commit)
      net.commit(comment)
    else
      log('Could not commit: neither the model object nor the network offers commit.')
      return
    end
    log("Committed the network with comment '#{comment}'")
  rescue StandardError => e
    begin
      if net.respond_to?(:commit) && !(mo && mo.equal?(net))
        net.commit(comment)
        log("Committed the network with comment '#{comment}' (network.commit)")
        return
      end
    rescue StandardError => e2
      e = e2
    end
    log("Commit failed: #{e.message}")
  end

  # ---------------------------------------------------------------- summary

  def self.report_summary
    log('')
    log('Refused fields:')
    if @refused_fields.empty?
      log('  none')
    else
      @refused_fields.keys.sort.each { |k| log("  #{k}: #{@refused_fields[k]}") }
    end
    unless @bad_values.empty?
      log('Unparsable numbers (cell skipped):')
      @bad_values.keys.sort.each { |k| log("  #{k}: #{@bad_values[k]}") }
    end
    log('Refused rows:')
    if @refused_rows.empty?
      log('  none')
    else
      @refused_rows.keys.sort.each do |t|
        @refused_rows[t].each { |id, msg| log("  #{t} #{id}: #{msg}") }
      end
    end
  end

  # ---------------------------------------------------------------- entry point

  def self.run
    data = constant_value('WWNET_DATA')
    unless data && !data.empty?
      puts('WWNet ICM import: WWNET_DATA is not set. Set it in the launcher to the *_ICM_exchange folder.')
      exit(1) unless ui_mode?
      return
    end
    reset_state(data)
    begin
      fatal("WWNET_DATA folder not found: #{data}") unless File.directory?(data)
      manifest = read_manifest(data)
      @stem = manifest['stem'].to_s.strip
      @stem = File.basename(data).sub(/_ICM_exchange\z/, '') if @stem.empty?
      log("WWNet ICM import (#{ui_mode? ? 'UI' : 'Exchange'} mode), stem #{@stem}, data #{data}")
      log("Manifest format: #{manifest['format']}, exported #{manifest['exported_at']}")
      net, mo, _db, desc = open_target
      log("Target: #{desc}")
      import_into(net, mo, data, manifest)
    rescue Fatal => e
      @log_lines << e.message
      $stdout.puts("WWNet ICM import failed: #{e.message}")
      save_log
      exit(1) unless ui_mode?
      return
    rescue StandardError => e
      @log_lines << "Unexpected error: #{e.class}: #{e.message}"
      $stdout.puts("WWNet ICM import failed: #{e.message}")
      save_log
      exit(1) unless ui_mode?
      return
    end
    log('')
    log("Elapsed: #{format('%.1f', Time.now - @started)} s")
    log("Log: #{log_path}")
    save_log
  end

  def self.import_into(net, mo, data, manifest)
    began = false
    begin
      net.transaction_begin
      began = true
      write_tables(net, data, manifest)
      net.transaction_commit
      began = false
    rescue StandardError => e
      if began
        begin
          net.transaction_rollback
          log("Unexpected error, transaction rolled back: #{e.message}")
        rescue StandardError => e2
          log("Unexpected error (#{e.message}); rollback also failed: #{e2.message}")
        end
      end
      raise
    end
    report_totals(net, manifest)
    report_summary
    validate_network(net) if mo || net.respond_to?(:validate)
    commit_network(mo, net, "WWNet export #{@stem}") if mo
  end
end

WWNetICM.run if defined?(WWNET_DATA)
